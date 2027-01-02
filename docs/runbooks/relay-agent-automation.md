# Runbook: the Relay agent VM automation, from scratch

Status: **switched on step by step.** A Flux unit is on when its file in `kubernetes/apps/clusters/ai/` says `suspend: false`, and a
host's part when its file in `ansible/host_vars/` says `present` and a signed release has carried it there. The steps are in
[From scratch](#from-scratch-the-order). Before its first run a part is tested offline only (`scripts/relay-agent-offline-check.sh`).
[Not proved](#not-proved) lists what the first run has to show.

This page is the index of the VM-per-agent provider's estate side (relay issue 1051). The owner's
requirement of 2026-12-25 is that everything is automated and built from scratch as code, with no
hand work on a Proxmox host or anywhere else. The rule it is held to: **a decision recorded once by a
reviewed pull request is fine; a value typed twice, or a command typed on a host, is not.** What is
left for a person is in [Human acts](#human-acts), each with the reason it cannot be automated.

The release plan governs the scope (`relay:docs/plans/2026-12-25-vm-provider/releases.md`): R0 is one
VM with dev-worker parity on `ai-node3`, with that host's VNet, DHCP, DNS and outer nftables table
(owner decision D21); R1 is the provider live on that host; R2 is the hub launching one agent. The
datacenter firewall is not part of the first version.

## The three tiers

Trust goes one way. A later tier never holds a credential of an earlier one.

| Tier | What it is | Who runs it | What it may touch | Its credential |
| --- | --- | --- | --- | --- |
| Owner bootstrap | `scripts/relay-agent-owner-bootstrap.sh`, run once | The owner, as `root@pam` on a host | Proxmox users, roles, tokens, ACLs, the capped store; the host's pinned key and pull timer; five OpenBao paths | `root@pam` on the host, and in OpenBao a login of ten minutes, with a token of the cluster given at a no-echo prompt |
| Host tier | `ansible/relay-agent-host.yml`, run by the host on itself | Each Proxmox host's root timer (role `ansible/roles/relay_agent_host_pull/`) | That host only: dnsmasq, the outer nftables table, the SDN guard, the deadline stop, the build seed | None. The host holds the release public key, the mirror URL and the tag pattern |
| API tier | Three Terraform objects and four Jobs in the cluster | Flux, from merged `main` | The Proxmox API, with two privilege-separated tokens | T-sdn and T-vm, read from OpenBao by two Kubernetes-auth roles |

What follows from the forge being Gitea, which ignores job environments, has no required approvals
and lets a workflow on any branch name any runner label and read every secret:

- **no credential of this work is a CI secret, and no workflow applies or signs anything.** A
  workflow here checks files, writes generated files back to a branch, opens a pull request, or
  publishes a signature the cluster made;
- the release signer runs in the cluster and logs in to OpenBao with its own ServiceAccount
  ([The release signature](#the-release-signature)). Because a signature says "a release tag on
  `main`" and not "by the owner", the forge's protected-tag rule says the second, and every release
  proves that rule before it publishes. Nor does it say "tested": that is asked before the tag is made;
- an approval is a merged pull request, not a button. Nothing of this work merges, and the estate's
  review bots, which do merge, must not merge these ([Who may approve](#who-may-approve)).

No apply, no image push and no signing runs from the owner's workstation.

## Inputs

A value is written in ONE of these files, by a reviewed pull request. A `null` is "not chosen yet",
and nothing renders, plans or converges from a value that is still null. No address, VMID, URL or
secret has a default.

| File | The one place for | Checked by |
| --- | --- | --- |
| `kubernetes/infra/relay-agent-identity/identity.yaml` | The node, pools, users, tokens, roles, ACL rows, VMID bands, the template VMID, storage ids and the store's size cap, the mirror URL, the release tag pattern | `scripts/relay_agent_identity.py` |
| `kubernetes/infra/relay-agent-sdn/vnets.yaml` | Per host: zone, VNet, `/24`, gateway, DHCP range, `apply`. The subnets are allocated in `docs/network-plan.md` in the same pull request, and a test compares the two | `scripts/relay_agent_sdn.py` |
| `kubernetes/infra/relay-agent-identity/site.yaml` | What is recorded nowhere else: that the Proxmox API's certificate is verified, the signing key's name, whether a state passphrase may still be generated, the cloud image, the VM profile, the test VM, the name of each gate run, and of the VM site (R2) its name, its request and its run | `scripts/relay_agent_site.py` |
| `ansible/relay-agent-vm-image-inputs.yml` | What the image is built from: the digest of the guest artifact of one relay release. The release, its commit and the root filesystem's hash and size are generated from it | `scripts/relay_agent_guest_units.py` |
| `ansible/host_vars/ai-node3.yml`, `ansible/host_vars/ai-node1.yml`, `ansible/host_vars/ai-node2.yml` | Each host's switches (`off`, `present`, `absent`), the minutes of notice before a network change, the storage paths of its health check | `scripts/tests/test_relay_agent_host_pull.py`, `scripts/tests/test_relay_agent_sdn_guard.py` |
| `kubernetes/components/relay-vm-site-approvals/kustomization.yaml`, `resources` | R2: who approves a VM site by merging. The list names the encrypted file `approver.sops.yaml` beside it, with the `sub` of the owner at the hub's sign-in service. It ships empty, and the file is not there | `scripts/relay_agent_pairing.py` |
| `kubernetes/components/relay-vm-site-approvals/approvals.json` | R2: the VM sites the hub accepts. It ships empty; each entry is a proposal of the automation that the owner merged | `scripts/relay_agent_pairing.py` |
| `kubernetes/components/relay-fleet-policy/policy-request.json`, `kubernetes/components/relay-fleet-policy/policy.json`, `kubernetes/components/relay-fleet-policy/policy-public-key.pub` | R2: the policy for fleet agents as the owner merges it, the same with its signature, and the public half of the key. They ship as placeholders | `scripts/relay_agent_runtime.py` |
| `inventory/hosts.yml` | The Proxmox hosts and their addresses, which exist already | the readers above |

One value of R0 comes from outside. **The relay release** (`relay_artifact` of the image inputs, the digest
of the release's guest artifact) is proposed by the automation, once a signed relay release has one, and decided by the merge
([below](#the-relay-release-and-the-image-built-from-it)). Everything else R0 needs is recorded. Later releases have open
values of their own: the approver of a VM site ([Pairing a site by a commit](#pairing-a-site-by-a-commit), R2) and the
firewall's inventory
(`kubernetes/infra/relay-agent-firewall/inputs.yaml`, R3).

### Host facts

Two inputs are facts of the hosts and not decisions: the CA certificate of the Proxmox API and the
networks of the cluster's links. Nobody copies them:

1. the owner bootstrap reads them on the host, checks that the node's API answers with a certificate
   that CA signed, prints them, and writes them to OpenBao (`af/relay-agent-iac/host-facts`, public
   values);
2. the signer CronJob publishes them in the read-only report;
3. `.gitea/workflows/relay-agent-plan-review.yaml` opens the pull request `relay-agent/host-facts`,
   which writes `kubernetes/infra/relay-agent-identity/host-facts.yaml` and everything generated from
   it, and shows the certificate's fingerprint, which the bootstrap printed too. On 2026-12-28 the
   fingerprint of the committed file and the one on the terminal of the bootstrap were the same:
   `691fe3a68fdddfa608223c7e881691c8d076e121914a94e1b7d73c2408048469`.

The same file records the host release the image is built from. The automation proposes it when the
host with the build seed has applied it and its commit pins the relay release `main` pins. It proposes a
later one only for an image that has to be built again: a build that failed, or another relay release
pinned on `main`. `scripts/relay_agent_host_facts.py` checks the form.

### The relay release, and the image built from it

Nobody copies a digest from a release's receipt or from the cluster. Two pull requests propose them. The owner merges the second, and instead
of the first a branch that starts from it, with [what a person adds](relay-agent-vm-image.md#the-relay-release):

1. **`relay-agent/relay-release`**: what the *next* image is built from. `.gitea/workflows/relay-agent-relay-release.yaml`
   looks in the estate's registry for the newest signed relay release with a guest artifact: after the merge that moves the hub's image,
   when somebody starts it, and every hour while the hub has VM sites. It verifies its
   signature and those of the VM agent's, the installer's and the Pi worker's image, and proposes the one digest with all that
   follows from it. A release without a VM agent is good for the image and the gates, and its text says so. Closing the pull request
   declines that digest. That includes what the release says of a VM site: it runs the installer's image, without a network, and keeps
   what that prints. A release whose installer cannot say it fails the run, with the reason.
   While VM sites are on, it proposes no release newer than the hub. When the image that stands has the guest of the new release, the
   pull request leaves the pin alone and has [the newer agent run from that image](relay-agent-runtime.md#an-agent-that-is-newer-than-its-image):
   its title says so, no image is built, and the second pull request is not needed.
2. **`relay-agent/vm-image`**: what agents *run* from. When the image of that release is built, the report of the
   change-notice CronJob names it, and the plan-review workflow proposes the name and the digest together with the VM agent, its
   installer, the turn driver and the release part, as one piece. It is held back while the hub is older than the release.
   When a site is approved, the same pull request [pairs it anew](relay-agent-runtime.md#pairing-anew): the hub keeps the image that
   a site was approved with. Its text says what to do before the merge.

Between the two merges nothing that runs changes, and with one merge for both its text says what does. Both carry the label `no-automerge`.

### What is generated, and is never typed

`scripts/relay_agent_site.py` writes every copy of those values, and two commit ids:

| Generated | From |
| --- | --- |
| `kubernetes/apps/relay-agent-iac/site/site-values.yaml`: every variable of the three modules (`pve_endpoint`, `source_commit`, `seed_version`, `apt_snapshot` and the rest), `pve_api_cidr`, the signing key's name | `identity.yaml`, `site.yaml`, `host-facts.yaml`, the inventory, and the commit of the release tag that `host-facts.yaml` names |
| the same file, `plan_commit` | Git: the last commit of `main` that changed what the workspaces plan from |
| `apply_nodes` in `kubernetes/apps/relay-agent-iac/sdn/terraform-sdn.yaml` | the rows with `apply: true` in `vnets.yaml` |
| the annotation `relay-agent-iac/spec-sha256` of each Terraform object, and of each live stage of the overlays `kubernetes/apps/relay-agent-iac/teardown/vm/kustomization.yaml` and `kubernetes/apps/relay-agent-iac/teardown/sdn/kustomization.yaml` | the rendered spec: what tells two plans of one commit apart |
| the generated block and five settings of `kubernetes/apps/relay-agent-jobs/probe-config.yaml`, and the API's CA in it | `site.yaml`, `identity.yaml`, `vnets.yaml`, `host-facts.yaml`, the inventory |
| `kubernetes/apps/relay-agent-iac/controller-sdn.yaml`, `kubernetes/apps/relay-agent-iac/controller-vm.yaml` | the reviewed controller of ADR 0052 (`kubernetes/apps/tofu-controller/`), for each pair of namespaces, and whether Flux may remove its admission rule: as `kubernetes/apps/relay-agent-iac/namespaces.yaml` says it of the namespace |
| `kubernetes/apps/relay-agent-release/site-values.yaml` | the signing key's name, the tag pattern, the mirror URL |
| `scripts/owner-ops/relay-agent-host-tag-protection.json` | the tag pattern |
| `kubernetes/infra/relay-agent-identity/relay-site-input.json`: this estate's half of relay's site input ([below](#the-site-input-of-relays-vm-agent)) | `identity.yaml`, `site.yaml`, `vnets.yaml`, the inventory, the edge's pin table, and the hub's origin in `ansible/roles/relay_agent_skill/defaults/main.yml` |
| `kubernetes/components/relay-vm-sites/site.json` (the hub's site file) and `kubernetes/apps/relay-agent-runtime/generated.yaml` (the installer's input, image and run), by `scripts/relay_agent_runtime.py` | that half, the endpoints, the Router and the model policy of the hub's cluster release `kubernetes/components/relay-cluster-release/release.json`, `vm-agent-release.yaml`, `vm-agent-release-part.json`, `host-facts.yaml` ([its page](relay-agent-runtime.md)) |
| `kubernetes/infra/relay-agent-identity/vm-guest-release.json`: of the pinned release, the digests of the turn driver in the guest, the VM agent's image and its installer's, and what that installer says of a VM site | the registry, by `.gitea/workflows/relay-agent-relay-release.yaml` or `.gitea/workflows/relay-agent-site-render.yaml` |
| `kubernetes/infra/relay-agent-identity/vm-agent-release.yaml` and `kubernetes/infra/relay-agent-identity/vm-agent-release-part.json`: the relay release that runs, with the VM image | that file, and the image build's ConfigMap `relay-agent-vm-image`, by `.gitea/workflows/relay-agent-plan-review.yaml` |
| the epoch in `kubernetes/components/relay-fleet-policy/deployment.yaml` | the signed policy beside it |

```bash
python3 scripts/relay_agent_site.py check     # is every generated file what its sources say?
python3 scripts/relay_agent_site.py render    # write them
python3 scripts/relay_agent_site.py show      # print the values and where each comes from
```

Nobody has to run `render`. On a pull request the job `relay-agent-site-render` of
`.gitea/workflows/relay-agent-site-render.yaml` does. **When a generated file is stale the job ends red on purpose, and
the patch is in its log:** one patch with all of them, packed. Whoever holds the branch saves the log, applies the patch at the top of
the branch, commits and pushes, so the copies are reviewed in the same diff as their source:

```bash
python3 scripts/relay_agent_site.py patch job.log | git apply --index
```

The job names the number of rows and the sum of the patch, and below the patch it says `The log is whole up to here.` When the log has lost a
row, the command says `NOT WHOLE` and gives nothing, so nothing is applied. Then whoever holds the branch:

1. starts the job `relay-agent-site-render` again, on the page of its run in the forge;
2. saves the new log, and runs the command again.

When it is not whole a second time, or when the job itself says that it prints no patch, it is not chance. Then the files come from the
programs that write them, on a clean checkout of the branch. **The steps of the job are the one place that says which programs, and in which
order:** the job `relay-agent-site-render` in `.gitea/workflows/relay-agent-site-render.yaml`, with its `env`. They write the lock files of the
modules, the packet-filter table, what follows from the pinned relay release, and last the site files. Each step says when it has nothing to
do, so none is left out. The one of the relay release fetches the signed guest artifact and verifies its signature before it writes, and no
other program writes what it does. Of the last step only the `render` commands are needed. All of it goes into one commit, and the next run
of the job compares it. The pull request says that it was so.

The job can only read, and pushes nothing. So no head changes under an approval, a held pull request keeps its label, and
the checks start by themselves with that push. The patch also has the provider lock files of the modules, the outer-filter table
with its hash (`scripts/relay_agent_outer_filter.py`; the packet-filter rules of each host before and after
are in `ansible/roles/relay_agent_outer_filter/files/generated/rule-sets.md`, so the reviewer reads them in
the pull request), and what follows from the pinned relay release (`scripts/relay_agent_guest_units.py`).

`plan_commit` is the one value that cannot be in the commit it names. So after a merge that changes a module,
`identity.yaml` or the image inputs the second job of that workflow, `relay-agent-site-values`, opens **one** pull request that moves it, from the
branch `relay-agent/site-values`. It carries the label `no-automerge`, which the review bots never merge, and the operator merges it
with the label on. When the forge refuses a step that is needed to bring it up to date, any but the status of the commit, the job closes
the pull request and ends red; a rerun of that job opens it again.
The job runs on `main` only and pushes to no other branch, and only what the generator writes
goes into its commit. A stale file on `main` fails it. **A pull request that a workflow opens starts no other workflow**: closing and
reopening it does. `scripts/gitea-owner-merge.sh ... --execute` does that by itself, once. The release public key comes
in a pull request of its own (`.gitea/workflows/relay-agent-plan-review.yaml`).

## From scratch: the order

Each step names the object that does it. A step with a person in it is in
[Human acts](#human-acts).

### 0. Decisions

Pull requests fill the files of [Inputs](#inputs). `bash scripts/relay-agent-offline-check.sh`
passes on each. `apply: true` on `ai-node3` is not merged yet at this point: a test refuses it until
the SDN guard is switched on for all three hosts and the outer table for `ai-node3`, which is one
pull request with it (step 4).

### 1. The applier, its OpenBao side, and the signer

**This work depends on ADR 0052** (`docs/decisions/0052-in-cluster-pull-applier.md`), a pull request of its
own that brings the controller, its CRD (`kubernetes/apps/clusters/ai/tofu-controller.yaml`,
`kubernetes/apps/tofu-controller/`) and a no-op proof. Nothing here installs a second one of any of
them. Flux then applies these trees from merged `main`, **each shipped suspended** and switched on by a
later pull request (act 27), in this order:

- `kubernetes/apps/clusters/ai/relay-agent-source.yaml` (`kubernetes/apps/relay-agent-source/`): where every unit below
  is read from. It is `main` of the public mirror, but only while the newest commit has the forge's signature
  (`docs/runbooks/relay-agent-applier.md`, "Condition 8: the two sources"). Without it none of them has a source;
- `kubernetes/apps/clusters/ai/relay-agent-guards.yaml` (`kubernetes/apps/relay-agent-guards/`): who may run and
  write what in the namespaces of the others. Every other unit waits for it;
- `kubernetes/apps/clusters/ai/relay-agent-iac.yaml` (`kubernetes/apps/relay-agent-iac/`): for each
  Proxmox token a pair of namespaces with one controller instance, the runners' rights and networks,
  the credential delivery and the provision Job;
- `kubernetes/apps/clusters/ai/relay-agent-release.yaml` (`kubernetes/apps/relay-agent-release/`):
  the release signer and the read-only report, for steps 2 to 4;
- `kubernetes/apps/clusters/ai/relay-agent-jobs.yaml`: the change notice, which offers every plan for
  approval, and the Jobs of steps 6 and 7. It is switched on after the bootstrap (step 3), whose token they mount;
- `kubernetes/apps/clusters/ai/relay-agent-iac-sdn.yaml`, and once the SDN is applied
  `kubernetes/apps/clusters/ai/relay-agent-iac-vm.yaml`: the three workspaces of step 5, which plan from
  the same public mirror at one commit of `main` (`kubernetes/apps/relay-agent-iac/source/source.yaml`).

`kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml` creates, in OpenBao: the six
Kubernetes-auth roles with their policies (the applier's two, the R1 gate's read of the provider's
test token, the VM agent's read of the runtime token, the two signers'), the two transit signing keys, the two policies of the bootstrap and the two state
passphrases. The two logins that go with those policies it makes for the hours of the bootstrap only:
`bootstrap_login.open_until` of `site.yaml` opens them, and `closed` there, or the first run of the Job after that time, takes
them away (act 11). It runs again by itself when one of its inputs changes. Once the owner has recorded that
the passphrases are recoverable (act 26) it never generates one again, and only then can a plan be
approved. Runbook: `docs/runbooks/relay-agent-applier.md`.

### 2. The release public key

The signer logs in, reads the public half of the key OpenBao made and publishes it. The next run of
`.gitea/workflows/relay-agent-plan-review.yaml` opens a pull request that adds it as
`relay-agent-host-release.pub` under `docs/keys/` and shows its fingerprint. Nobody copies a key.

### 3. The owner bootstrap, once

Two logins to OpenBao are opened for these hours ([The two logins](relay-agent-bootstrap.md#the-two-logins)), and the owner runs
`scripts/relay-agent-owner-bootstrap.sh`: `host` on every host, `identity` on `ai-node3`. `host` pins the release public key
of this repository, and no other, at `/etc/relay-agent-host/release.pub`, and installs the pull timer. `identity` measures the
host first (free memory and disk, the VMIDs and the subnets in use, the privilege names, that OpenBao
and the applier's side are there) and changes nothing if one is wrong; then it creates the capped
store, the automation users, roles, tokens and ACLs from `identity.yaml`, writes the four token values
straight into OpenBao, records the host's public facts ([Host facts](#host-facts)), reads everything
back and revokes its token. No token is shown, stored in a file or passed as an argument. Its logic is
`scripts/relay_agent_bootstrap_lib.py`; its runbook is `docs/runbooks/relay-agent-bootstrap.md`.

### 4. Host tier

1. A pull request switches the host roles on: the SDN guard on all three hosts, the rest on
   `ai-node3`, and `apply: true` for `ai-node3` in `vnets.yaml`.
2. The owner creates a release tag on that commit of `main`, or on a later merge commit. The cluster signs it and the release
   workflow publishes the signature ([The release signature](#the-release-signature)). A commit on which
   `relay_artifact` is still null gives a **release without an image**, for the hosts alone. It is published only when
   nothing in the commit can build or start a VM (both workspace units suspended, no approval, no release of an image
   recorded, no run of the gate, the build seed `off` on every host) and when no release before it had an image. The run
   and the host's log then say `no image in this release`. Any other is refused by name. The image is built from the
   first release a host applies that pins the relay release `main` pins
   and that was made with the build seed on (step 16 of the order) ([Host facts](#host-facts)).
3. On each host the root timer (`ansible/roles/relay_agent_host_pull/`) fetches the public mirror
   every five minutes and applies a tag only if it matches the pattern, carries a valid signature
   under the pinned key, points at a commit on `main` and has a higher sequence than the last one
   applied. The pinned key must be the one `main` pins. A tag that fails changes nothing on the host.
   It never goes back to an older tag. When there is no newer tag it compares two live
   readings with those of the last converge (this host's VNet bridge, the loaded outer table) and
   converges the applied release again if one changed. **The first SDN apply therefore needs no
   second tag**: the bridge appears, dnsmasq starts on it by itself, and the checks run again.
4. It runs `ansible/relay-agent-host.yml` on itself with a local connection, in this order:
   the preflight asserts; the outer nftables table under its own local dead-man
   (`ansible/roles/relay_agent_outer_filter/`); the SDN guard
   (`ansible/roles/relay_agent_sdn_guard/`); DHCP and DNS for the VNet, never on a bridge of the LAN
   (`ansible/roles/relay_agent_vnet_dns/`), whose service needs the table; the deadline stop
   (`ansible/roles/relay_agent_vm_deadline_stop/`); the build seed
   (`ansible/roles/relay_agent_vm_build_seed/`).
5. When a release changes the host's network inputs, the wrapper first raises the alert
   `HostNetworkChange` ([The notice](#the-notice)) and converges only on a later run, at least ten
   minutes after the alert can have been delivered. It logs the nftables rule set before and after and
   the difference of every file. It arms the outer filter's dead-man before a load, needs three good
   health readings to cancel it, and otherwise lets it fire and marks the release blocked on that host.
   Then it raises the same alert again, phase `after`, with the outcome.

No root credential for a host exists anywhere but on the host. Runbook:
`docs/runbooks/relay-agent-host-pull.md`.

### 5. API tier

Three Terraform objects, each planned by the controller of its namespace from the pinned commit of
merged `main` and applied only after its plan is approved ([Approving a plan](#approving-a-plan)). Each
waits for the one before it: the VM unit depends on the SDN unit, which is ready only while the SDN
workspace is, and inside the VM unit the pool depends on the template. No reference crosses a
namespace.

| Order | Terraform object | Module | Token | Does |
| --- | --- | --- | --- | --- |
| a | `kubernetes/apps/relay-agent-iac/sdn/terraform-sdn.yaml` | `kubernetes/infra/relay-agent-sdn/` | T-sdn | The zone, VNet and subnet of each host with `apply: true` |
| b | `kubernetes/apps/relay-agent-iac/vm/terraform-template.yaml` | `kubernetes/infra/relay-agent-template/` | T-vm | Imports the checksum-pinned Ubuntu 24.04 cloud image on `ai-node3` and creates the stopped build VM, whose cloud-init user-data is the seed the host tier wrote |
| c | `kubernetes/apps/relay-agent-iac/vm/terraform-pool.yaml` | `kubernetes/infra/relay-agent-pool/` | T-vm | The one test VM, a linked clone, while `test_vm.enabled` of `site.yaml` is true. It reads `template_vmid` and `image_digest` from the ConfigMap `relay-agent-vm-image`, which is empty until a verified template exists; until then the module refuses the plan for the two missing variables |

State is a Kubernetes Secret per workspace, encrypted by OpenTofu on the client with a passphrase
that lives in OpenBao, one per namespace. The Talos control-plane modules have no Terraform object and
stay out of this applier.

### 6. The image

The release tag the image is built from is `image_release_tag` of `host-facts.yaml`; its commit and its
version are generated from the name.

`kubernetes/apps/relay-agent-jobs/image-build-job.yaml` (driver `kubernetes/apps/relay-agent-jobs/relay_agent_vm_job.py`) is a
CronJob that looks every five minutes for the build VM of these inputs and starts it. The VM converges
itself: cloud-init starts a detached unit (`scripts/relay-agent-vm-build-guest.sh`) that checks out
this repository at the verified commit and runs the image role (`ansible/relay-agent-vm-image.yml`)
with a local connection. The Job reads the result through the guest agent, waits until the guest says
that the image is sealed and powers off, removes the cloud-init drive and the relay release's disk,
converts the VM to the template and publishes the ConfigMap `relay-agent-vm-image`.

**Nobody re-runs it.** A run that finds no build VM yet, or a host too hot to start one on, ends well
and the next one looks again; a build whose run was cut off is taken over by the next. A build the guest
itself reports as failed, or whose VM went off before it was sealed, stays failed, on purpose. The
repair is a fix on `main` and a new host release; the automation then proposes what replaces the VM
([the image build](relay-agent-jobs.md#the-image-build)).

Why this path: a build on a CI runner would need a Proxmox credential in CI and is moved to R3; the
provider uploads a snippet only over SSH to the host, which is forbidden, so the seed comes from
the host tier; the cloud image has no guest agent, so OpenTofu cannot wait for the build; and the
role removes sshd and cloud-init, so only a local connection inside the VM survives to the checks.

### 7. The gates

| Gate | Object | Result |
| --- | --- | --- |
| R0 | The first approved plan of the pool object, then `kubernetes/apps/relay-agent-jobs/parity-probe-job.yaml` (a CronJob; settings `kubernetes/apps/relay-agent-jobs/probe-config.yaml`), which finds the test VM by itself, starts it when the host is cool enough and powers it off at the end: the probe goes in through the guest agent's file write and its result comes back through the file read, on the build pool only (D22) | ConfigMap `relay-agent-vm-parity-r0`. Then a pull request sets `test_vm.enabled` to false and the next approved plan destroys the test VM |
| R1 | `kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml`: with the provider's test token and relay's operator CLI it runs the six clauses of R1 on VMs that the CLI makes, and removes them ([its page](relay-agent-jobs.md#the-r1-gate)). It is suspended until the R1 pull request names its image and its run | ConfigMap `relay-agent-vm-gate-r1` of namespace `relay-agent-gate` |
| R2 | The hub's and the VM agent's manifests and their switches, all off: `docs/runbooks/relay-agent-runtime.md` | The relay repository's gate (`relay:docs/runbooks/vm-agent.md`) |

The Jobs are applied by `kubernetes/apps/clusters/ai/relay-agent-jobs.yaml`; runbook
`docs/runbooks/relay-agent-jobs.md`.

**Acceptance of R0, the network.** From the R0 test VM (the probe VM) and the build VM, and later from every
agent VM: no connection to `192.168.2.36` (the LAN registry) on any port, and none to the LAN,
`192.168.0.0/23` and `192.168.2.0/24`, other than `192.168.2.51` tcp 443. How it is proved and where an attempt shows:
`docs/runbooks/relay-agent-outer-filter.md`, "The negative probe".

**Heat stops all of it.** No Job starts a VM while `ai-node3`'s five-minute average is at 88 C or its fans
are above 60 %, or while either cannot be read; at the stop limits a running VM is powered off, and nothing
starts again until the operator's word is recorded (act 28). The limits and the alerts are in
`docs/runbooks/relay-agent-jobs.md`, "Heat".

### The notice

Nothing here changes a host's network without ten minutes' notice, and nobody sends that notice. It is the
Prometheus alert **`HostNetworkChange`**, severity `info`, with a `change_id` and the phase `before` or
`after`. Alertmanager sends it to its receiver `ntfy`, by a route of its own; every other info alert stays
undelivered. No program here knows an address to send anything to.

| Change | What raises the alert | When the change may start |
| --- | --- | --- |
| A host converges its own network (tier `host`) | The pull wrapper writes a metric into node_exporter's textfile directory (`ansible/roles/relay_agent_host_pull/`) | A later timer run, ten minutes and three more after the notice, while the host's exporter still serves it |
| An SDN apply, which reloads networking on every host (tier `api`) | The change-notice CronJob labels its ConfigMap, which kube-state-metrics exports (`kubernetes/apps/relay-agent-jobs/change-notice-cronjob.yaml`) | Its approval is offered ten minutes and two more after that Job has seen the alert firing, and starts with the merge |

The rules are `kubernetes/apps/infrastructure/monitoring/host-network-change-rules.yaml`; the route is in
`kubernetes/apps/infrastructure/monitoring/kube-prometheus-stack.yaml`. That the alert really reaches `ntfy` is held by
`scripts/tests/test_relay_agent_network_change_alert.py` and the cases of `alertmanager-routes.test.txt`. A message on the
agents' bus is not this automation's: the session that leads the work sends it.

## The release signature

| Step | Who | What |
| --- | --- | --- |
| 1 | The owner | Creates the tag `relay-agent-host-<next number>` on a commit of `main` for which `script-tests` and `relay-agent-guest-units` passed. Both run after the merge, so the tag waits for their end. `scripts/relay-agent-host-tag-check.py` asks the forge for the two runs of exactly that commit and stands in front of the operation, on the same line (act 14): **this is the only check of the tests that comes before the signature** |
| 2 | `kubernetes/apps/relay-agent-release/host-signer-cronjob.yaml`, every five minutes | Reads the public mirror, and which commit of `main` is verified ([below](#which-main-the-signer-means)). Signs a tag that matches the pattern, is on the verified `main`, descends from the last signed release and has a higher sequence. Refuses any other by name, and its run fails. A tag that was signed and then moved is refused for good. Script: `scripts/relay_agent_host_signer.py` |
| 3 | `kubernetes/apps/relay-agent-release/report-server.yaml` | Publishes the signature and the public key, read only, over TLS under the estate's CA. It holds no credential |
| 4 | `.gitea/workflows/relay-agent-host-release.yaml`, started by the tag | Proves the protected-tag rule (it tries to create a covered tag itself and stops if the forge lets it), looks once more whether the tests of the push of that commit passed, fetches the signature (`scripts/relay_agent_report.py`), verifies it under the public key on `main` (`scripts/relay-agent-host-sign.py`) and pushes the tag `<release tag>.sig` |
| 5 | Each host | Verifies everything again under its own pinned key |

The signer's login is the ServiceAccount `relay-agent-host-signer` of the namespace
`relay-agent-release`, bound to one Kubernetes-auth role that may sign with one key. **No token that
signs is stored anywhere**, in the forge least of all, so there is none to mint, paste or renew.

**A signature says "a release tag on the verified `main`", and nothing more.** It does not say "tested": the signer has no
login at the forge and cannot see a test. That is why step 1 asks, before there is a tag.

### Which main the signer means

The commit that source-controller has checked with the forge's key, and what is below it: the revision of the GitRepository
`relay-agent-verified` (`kubernetes/apps/relay-agent-source/source.yaml`), the source every unit of this work reads. The
signer may get that one object and no other of its namespace. The mirror only gives it the commits and the tags.

- **Before the first signed merge exists** that source has no revision. Then nothing is signed, and there is no signer
  either: its own unit reads the same source.
- **While the newest commit of `main` has no good signature of the forge**, the source is not ready, although it keeps its
  last artifact. The signer's run ends with exit 2, signs nothing, and publishes no new key or host facts. The next signed
  merge ends that; a release tag made meanwhile is signed then and needs nothing.
- **Right after a merge** the source works on the new commit for some seconds; the signer asks it again, for about a minute.
  The mirror may also be behind the source, or the source behind the mirror. The run says so and ends, or refuses the tag as
  "not on the verified main"; the next run five minutes later signs it. If the release workflow met that refusal, run it
  again.

To stop the signer: `suspend: true` in the `spec` of its CronJob, by a commit that Flux has applied, and no Job of it active.
To suspend the unit `relay-agent-release` stops only Flux; the CronJob goes on.

Its result, the ConfigMap `relay-agent-host-signatures`, is also its memory: the highest signed number, and the commit each
tag was signed for. Flux prunes neither it nor its namespace before stage 4 of the [teardown](#teardown-order).

A release that was refused or cut off is repeated by re-running its workflow run. A tag that must not
be released is left alone and the next number is used: a sequence is never reused.

The run writes the tag `<release tag>.sig` once and replaces none. It ends green on one that is there already only when that
is an annotated tag on the release's commit and its signature verifies.

- **The run says that it is not an annotated tag on that commit**: the operator reads the message in it. If it names this
  release tag with another commit, the release tag was moved after it was signed. That is an incident: the operator stops,
  both tags stay, and the next number is used. Otherwise they record the run's id and the object id of the signature tag,
  delete that tag, never the release tag, and re-run the run, which then pushes the right one (act 46). A host refuses a
  signature tag that is not annotated, so such a release stands still until then.
- **The run refuses the message, or the signature in it**: nothing is deleted before it is known why. The key on `main` can be
  another one than when the release was made.

**Nobody signs for a re-run.** The signer keeps the signature of each release and signs none twice; the re-run fetches the one
that is published, verifies it and pushes it as a tag. If the signer had lost its records, it would sign the release tags on the
verified `main` once more by itself, with its own login: also then no person signs, and no key of the owner's is needed. A
re-run that gets no signature within 25 minutes, or one that the key on `main` does not accept, ends red: then the next number
is used.

## Approving a plan

Nobody looks a plan up in the cluster and nobody types its id.

1. The controller plans. The change-notice CronJob
   (`kubernetes/apps/relay-agent-jobs/change-notice-cronjob.yaml`, every five minutes) reads every
   waiting plan and writes a report: the plan's id, the hash of the spec it was made from, its whole
   readable text, and for a network change the notice and the hosts' guards.
2. For the SDN plan the same CronJob first raises the ten-minute notice ([The notice](#the-notice)),
   and refuses to raise it unless every host of the inventory reports its SDN guard ready. On the host with `apply: true` the guard
   is ready only while the outer table is loaded.
3. `.gitea/workflows/relay-agent-plan-review.yaml` (every fifteen minutes while the unit `relay-agent-release` is on, after every
   push to `main` that matters, and at once when somebody starts it; script `scripts/relay_agent_plan_review.py`) opens a pull request from the
   branch `relay-agent/approve-<workspace>`. Its description is the plan: id, hash, full text. Its
   change is three lines, `approvePlan`, its annotation and a number that goes up, written by
   `scripts/relay_agent_approval.py`.
4. **The reviewer reads the plan there and merges, or does not.** The pull request carries the label
   `no-automerge`, which the review bots never merge (ADR 0052). Merging is the approval. Closing
   the pull request approves nothing; it opens again while the plan waits.
5. The controller plans once more and applies only a plan with the approved id.
6. When the plan waits no more, the same workflow opens the pull request
   `relay-agent/clear-<workspace>`, which empties the approval. Merge it the same day: an approval
   that stays would also approve a later plan of the same commit, such as a drift plan (six hours at
   the earliest). Then read in the cluster that the clearing has arrived: step 6 of
   [Approving a plan](relay-agent-applier.md#approving-a-plan) has the two commands. While an approval stands, `plan_commit` is not
   moved, a pull request that was open to move it is closed, and the offline check refuses any change to that workspace.

A plan is **not** offered, and an open approval pull request is closed, when any of this fails: the
report is older than 30 minutes; the plan was made from another commit or another spec than the
committed one; an approval stands already; a state passphrase may still be generated (act 26); the
plan's text is missing, too long to show whole, holds a control or direction character with which a line would read
differently from what it says, or looks as if it holds a credential; for a network
change, the notice was not raised or never seen firing, its ten minutes are not over, or a guard is not
ready now. The reason is in the workflow's log. One that is open and cannot be brought up to date, because the forge refuses the
new text for example, is closed as well, and the run fails; it opens again with the next run that works.

A merged approval of a plan that was replaced meanwhile applies nothing: the ids or the hashes differ,
and `scripts/relay_agent_approval.py check` fails on `main` until it is cleared. The controller itself
compares the id only, so a spec that changed at the same commit just before the merge would be a gap. The
API server closes it: the admission rule `kubernetes/apps/relay-agent-iac/approval-admission.yaml`
refuses an object whose approval names another spec than its own. What is left is another plan of the same pin,
made between the apply and the clearing commit, for instance after drift on Proxmox: it is applied. Six hours is the window.
The owner has accepted that standing approvals carry this risk for drift on Proxmox (D24).

**An approval that is not for what `main` has now** is cleared in the same way: the pin moved, or a site value changed, in a
merge around it. The workflow opens `relay-agent/clear-<workspace>` at once, whether or not a plan waits and without a report
too, and offers no approval until it is merged. Where several stand, there is one pull request for each, and each empties all of
them, because the check is red on every pull request while one is left. Merge one of them; the next run that has a report closes
the others, which then change nothing.

### Who may approve

The owner. The estate's reviewer (`ansible/roles/pr_reviewer/defaults/main.yml`) merges a pull request
by itself when its author is on its list, both review bots are content and CI is green. Two things
keep it away from an approval:

- the pull requests of this automation are authored by the job's own user, which is not on that list.
  A test holds that;
- a pull request by somebody on the list (a dev worker, the workstation's bot) that carries the
  approval lines is stopped by the reviewer's owner-only paths, **once the owner has put the paths of this work into
  them**.

**Where that list lives.** The reviewers run in packaged mode (`ansible/group_vars/reviewers.yml`). They read
`owner_approval_paths_by_repo` in `policy.json`, on `main` of `chifor/reviewer-coord`, before every merge. The role variable
`pr_reviewer_owner_approval_paths_by_repo` only feeds the legacy reviewer: neither its merge nor a converge of the reviewer
VMs protects a path. So it is **an act of the owner, and the first one**: the lines that the variable has for
`cchifor/ailab` go into `policy.json`, the `epoch` stays as it is, and both reviewers report the new digest
(`docs/runbooks/dev-workers.md`, "Protected files and the reviewer policy"). Before that a bot can merge an approval.

The variable is the copy in this repository, and the list the owner copies from. It has every file of this work that
makes, shows, checks or carries out a decision: the applier's objects and guards, the identity, the keys, the signer, the
Jobs, the scripts, the workflows, the tests, the edge, the alerts, and what a signed release runs with on a host, the
hosts' `host_vars`, the inventory and the login to OpenBao included; Flux's own files, the three checks that `main` requires
and the runners they run on; and what runs with the owner's token, `scripts/gitea-owner-merge.sh`, `scripts/gitea-owner-op.sh`
and `scripts/owner-ops/`. Some entries are places that stay empty: Ansible would run a file there on a Proxmox host with no
play naming it. A test finds a new file that is missing **from this
copy** (`WhoMayApprove` in `scripts/tests/test_relay_agent_iac_manifests.py`). It cannot see `policy.json`.

### The owner's act that fills the list

The code of this work is merged in parts by the two reviewers, and its paths go on their list with one act after the last of
them: otherwise the owner would have to approve every part. The act says what it begins to protect. It comes **after the last part and before the first unsuspend, the first act on a host and the first
credential**. `scripts/relay_agent_final_cut.py` does the comparing; nobody does it by eye.

**Before step 1** it is settled which paths belong to the key that signs the forge's merges. The list has the files of the key and
its settings; what the cluster runs is put together from more files than these. Each of those that has a say in the settings joins
the list, or a recorded decision says why not (`docs/runbooks/gitea-merge-signing.md`, "Before anything pins this key").

1. `make <commit> <list before>` writes the manifest `relay-agent-final-cut.json`: every file below the new entries with its
   mode and its git blob id, as `main` had it at the commit of the final reviewed cut. The new entries are the paths that the
   list at `<list before>` has not. For the act itself the tool of step 4 takes the **live** list there, so the manifest covers
   every path that the act begins to protect. An entry that names no file is refused, but when its files come later by a pull request
   of their own (`NAMED_BEFORE`, empty today): it prints it as
   `named before they exist`.
2. `compare --manifest relay-agent-final-cut.json`, with a forge token on standard input. It refuses by name a file that is missing,
   changed or added, and while [the merge rule of `main`](relay-agent-bootstrap.md#the-merge-rule-of-main) is not live or the tests
   of `main` are not green. It prints the SHA-256 of the manifest and the commit for the text of the pull request.
3. `live`, from a machine with the context `admin@ai` that may `list` the kinds the script names (roles' bindings, network policies, admission policies and their
   bindings, webhooks, Flux units and releases, and namespaces; no Secrets). It refuses while a Flux unit of ours is not suspended,
   while a namespace of ours exists already, and when anything in the cluster aims at one. The built-in role `view` cannot
   list the bindings and the kinds of the whole cluster.
4. The pull request to `chifor/reviewer-coord` holds both files. The manifest is a file of its own, because the reviewers refuse a
   policy with a member they do not know. Only the owner merges there, so the act covers it. It is merged with a merge commit, as always: its date is the moment of the act.
   `scripts/reviewer-list-complete.py` does steps 1, 2 and 4 in one: it makes both files, compares, opens the pull request and merges
   the reviewed commit (`docs/runbooks/dev-workers.md`, "The act that completes the list").
5. When both reviewers report the new digest, `compare` without a manifest: it reads both files from there, wants every path of ours on
   the list, and compares `main` **as it was when the act was merged**. The bootstrap asks the same before the first token. A change
   after the act had the owner's approval; it is shown and no reason to refuse.

When something of ours was changed before the act and is right, steps 1 and 2 are done again for the new commit.

Read the plans without the forge, with no credential:
`python3 scripts/relay_agent_report.py approvals --out <file>`, from a machine on the LAN.

## Pairing a site by a commit

For R2, and **shipped switched off**. The hub accepts a VM agent only as an approved site. Without this part an
administrator reads a pairing code and types it into the hub. With it the approval is a merged pull request, and
nobody types a code or copies a key.

| # | Where | What it does |
| --- | --- | --- |
| 1 | The relay repository's installer, in the agent's namespace `relay-vm-agent` | Makes the site's key and writes what it asks to be approved with into the ConfigMap `relay-vm-site-approval-request` |
| 2 | `kubernetes/apps/relay-agent-pairing/collector-cronjob.yaml` (`scripts/relay_agent_pairing_collector.py`) | May get that one ConfigMap and nothing else there. Publishes its six public members, each in its form, in the read-only report as `/v1/site-approval-request.json`. Anything else is refused and not repeated |
| 3 | `.gitea/workflows/relay-agent-pairing-review.yaml` (`scripts/relay_agent_pairing.py` `review`) | Has the hub's own program, from the hub image that `kubernetes/apps/apps/relay/relay.yaml` pins and without a network, write the entry into the approvals file. Proves that the file gained that entry and nothing else. Puts [the policy for that site](relay-agent-runtime.md#what-the-policy-says) beside it, not signed yet. Opens the pull request `relay-agent/site-approval`, with the label `no-automerge` |
| 4 | `.gitea/workflows/relay-agent-pairing-check.yaml` | Checks the file. Once pairing by a commit is on, it also builds `kubernetes/apps/apps`, the tree that Flux builds the hub from, and refuses when the hub would get anything but this file, with the approver's subject put in by the one ExternalSecret beside it, and asks the hub's own reader. A later component of the hub's overlay or a patch above it could change that, so it runs for a change of any component and of anything in that tree. That no other unit brings a second ConfigMap of that name is a question of the required check `manifests` |
| 5 | The owner merges | That is the approval, in the name of the [approver](#the-approver) |
| 6 | `kubernetes/components/relay-vm-site-approvals` | Gives the file to the hub with the approver's subject in it. The hub pairs the site only when every member is as approved and the approver is an administrator of its tenant at that moment |

The same pull request writes `approved-input.json` beside the approvals: what else the hub keeps of the site from that moment
(the image, the runtime, the egress policy, the size, the workspace), and the form of the agent's pod. A later change of one of the first is
refused until the site is [paired anew](relay-agent-runtime.md#pairing-anew). Another form of the pod is refused as long as the site is approved
([A release that changes the agent's pod](relay-agent-runtime.md#a-release-that-changes-the-agents-pod)). **A change of a row of that file without a new key in
`approvals.json` is never merged**: it would only silence this check, and the installer would stop instead.

A site that asks for nothing any more, an entry that is in the file already, and a report that is old or cannot be
read each close an open proposal. The last also fails the run.

**The policy has two pull requests more**, from the same workflow (`scripts/relay_agent_policy_request.py`): `relay-agent/policy-request`,
when the merged policy runs out, does not say any more what is to be, or has an epoch that was taken by another one, and
`relay-agent/fleet-policy`, with [the signature](relay-agent-runtime.md#who-signs-the-policy) that the cluster made of the merged one. Both
carry the label too.

**A report that cannot be read, or does not say which epoch was taken last, does not close these two.** An open one stays as it is, and the run
fails and says that the answer is missing. The next run asks again. The approval above is closed when the report does not say what the site
asks for, because that is what it proposes. When only the last epoch is missing, it stays too, even if the site asks with another key by then:
after a red run nobody merges it before the next green one. `relay-agent/fleet-policy` is closed without any report when it is for another
policy than the merged one, or when that one has ended.

**An open policy keeps its commit from day to day**, with its checks and its approvals, in `relay-agent/site-approval` too. It is made anew when
something else than its first day would be different, or when half of its time is over.

**The switch** is `suspend` in `kubernetes/apps/clusters/ai/relay-agent-pairing.yaml`. [One merge of R2](relay-agent-runtime.md#merge-c-r2-on)
turns it on together with the VM agent and its hub's side, and three commands write that change. The check refuses this switch without the
approver, and without the component in the hub's overlay `kubernetes/apps/apps/relay/kustomization.yaml`. With it goes the schedule of
`.gitea/workflows/relay-agent-pairing-review.yaml`, whose two lines are a comment until then: a test refuses the unit without it. It needs:

- a hub release that contains `RELAY_VM_SITE_APPROVALS_FILE` and `vm-site-approvals.js`: Relay v0.31.0 or a later one. A hub that
  knows the setting does not start with it unless its VM sites are on;
- the agent's namespace: a Role cannot be made in a namespace that is not there. `kubernetes/apps/relay-agent-runtime/namespace.yaml`
  brings it, with a switch of its own. Both are on in [one merge](relay-agent-runtime.md#the-merges-of-r2), and this unit waits for that one;
- a runner that can pull the hub's image. Its Docker may need a login for that
  (`docs/runbooks/registry-cache.md`, "Pulling with Docker").

### The approver

An entry must name who approved it, as the hub's sign-in service does: `<issuer>|<subject>`. This repository is mirrored in
public, and the owner's subject is nobody's business. So an entry has the words `{{.approver_subject}}` in its place, and
External Secrets puts the subject in, inside the cluster, from a Secret that is encrypted in Git. The hub mounts the result.

The operator runs one command, once, and the owner only merges what it wrote. The subject is that of the owner's account at the hub,
which the hub knows since the owner's first sign-in: the operator reads it there (table `users`, column `subject`, what stands after the `|`).
The command asks for it and never takes it as an argument:

```bash
python3 scripts/relay_agent_pairing.py approver
```

It needs `sops`, encrypts for the cluster's key (`.sops.yaml`), writes `approver.sops.yaml` and lists it in the component. The
two changed files go into the pull request of the switch. An entry with a subject written out is refused. A wrong subject opens
nothing: the hub approves a site only when the subject is an administrator of its tenant at that moment.

The hub's log names the digest of the approvals file. It is that of the file the hub mounts, with the subject in it, and not
that of the file in Git.

### The site input of relay's VM agent

Relay installs its VM agent from one JSON file per site (relay repository, runbook `vm-agent.md`, "The site input
file"). `kubernetes/infra/relay-agent-identity/relay-site-input.json` is the half that this estate decides. It is generated
from the same functions as the configuration of the R1 gate's CLI, so the gate tests what R2 will be told. `scripts/relay_agent_runtime.py` reads it and adds the other half
([The VM agent and the live hub](relay-agent-runtime.md)).

- **`site.workspace.sizeGiB` is the one size of an agent's workspace disk** (`relay.workspace_disk_gb` of `site.yaml`; the
  test VM has a size of its own, `test_vm.workspace_disk_gb`). The file has no `policy`: relay's installer writes the
  size profile from the approval, and it refuses an input that states `policy.sizeProfiles`. `policy.maxWorkspaceGiB` no
  longer exists there.
- **`proxmox.volumeVmids`** are the VMIDs of the holders of workspace disks, inside `vmidBand` (`agent_holders_from` of
  `site.yaml`). The band ends where the R1 gate's begins.
- **`proxmox.templateDisks`** is `["scsi2"]` as soon as the template has a cache disk (`cache_disk_gb`), and is absent
  without one: relay refuses a template with a disk that is not named there.
- **The size profile has no `templates`**, because the template states neither balloon nor shares.
- **`site.release.minAgent` is `0.1.0`**, the version of relay's VM agent. Relay refuses an input that asks for a higher one.

**Not in it, because the hub or a relay release decides it**: the rest of `site.release` (the images, the digests, the turn
driver, the endpoints), `kubernetes`, `identity`, `references`, `fleetBinding`, `network` and `install`.
`scripts/relay_agent_runtime.py` adds them, and relay refuses the file until they are there.

## Human acts

This is the complete list; [the acts in order](#the-acts-in-order) says when each comes and what waits for it. Anything a
person does that is not a row here is a defect: report it, do not do it by hand. "Done by" names the one object that carries the act.

**"Owner" in the third column means: this act waits for the owner's own yes.** Where the row adds "delegable to the operator by the
owner's recorded word", the owner has given that word (26 December 2026), and the operator may approve the act instead. The operator
runs the acts of both kinds. A merge that carries several acts waits for the owner as soon as one of them does. Before each act the
person who approves sees what runs, what it changes, how it is undone, and the reviewed files at exact commits.

Before a merge the approval and its time go into the pull request as a comment, and one kind is never written as the other: the
owner's yes as the owner's, a delegated one as "approved by the operator, delegated by the owner", with the date of the owner's word.
Then the operator merges with `scripts/gitea-owner-merge.sh`. Where a value is compared, the output of both sources goes into the
comment as it is. Behind a delegated act stands one person where there were two, and no check can tell a merge with an approval from
one without: what remains is the comment, and that both reviewers approved exactly that commit. The root login of OpenBao with a
password and deleting the owner's own data stay the owner's.

| # | Act | Who | Exact command or commit | Done by | Why a person |
| --- | --- | --- | --- | --- | --- |
| 1 | Record the VMID bands, the pools, the storage ids with the size cap, and the release tag pattern | Owner merges; operator proposes | A pull request to `identity.yaml` | field: `kubernetes/infra/relay-agent-identity/identity.yaml` `agent_band` | A decision. What this file says is what the bootstrap grants |
| 2 | Record the VNet of each host and which host is applied | Owner merges; operator proposes | A pull request to `vnets.yaml`, with the subnet's row in the address registry. To make an apply again that a host's guard undid: `apply_round` one higher, and nothing else (`docs/runbooks/relay-agent-sdn.md`, "Apply again") | field: `kubernetes/infra/relay-agent-sdn/vnets.yaml` `apply` | A decision: an address range is allocated, and an SDN apply reloads networking on every host |
| 3 | Have the next image built from a relay release, or [agents of that release run from the image that stands](relay-agent-runtime.md#an-agent-that-is-newer-than-its-image) | Owner | The operator makes a branch from the pull request `relay-agent/relay-release`, with [the installer's part of the comparison with Relay](relay-agent-runtime.md#at-each-relay-release). When its title says that an image is built, the commit of the parity probe that was read goes there too. The owner merges that pull request, and the automation closes its own (its text says both) | workflow: `.gitea/workflows/relay-agent-relay-release.yaml` | A decision: which code every agent will run |
| 4 | Record the site values that are recorded nowhere else: the cloud image and its hash, the VM profile | Owner merges; operator proposes | A pull request to `site.yaml` | field: `kubernetes/infra/relay-agent-identity/site.yaml` `file_name` | A decision |
| 5 | Merge the pull request that records the hosts' public facts: the CA certificate of the Proxmox cluster and its link networks | Owner | Merge `relay-agent/host-facts`, after comparing the certificate's fingerprint with the one the bootstrap printed | field: `kubernetes/infra/relay-agent-identity/host-facts.yaml` `proxmox_ca_certificate` | It is the root of trust for every API call. Nobody copies it; accepting it is a decision |
| 6 | Switch the host roles on, with the health inputs: the SDN guard on all three hosts (for the two others it is part of what the owner approves with the bootstrap: this act, and the run of `host` there in act 12; the one switch for them is `host_pull.other_hosts` in `identity.yaml`), the rest on `ai-node3` | Owner merges; operator proposes | A pull request to the hosts' `host_vars`, together with `apply: true` | field: `ansible/host_vars/ai-node3.yml` `relay_agent_host_outer_filter_state` | A decision to change a host's network |
| 7 | Ask for a new run of the R0 probe, or name the R1 run with its image | Owner merges; delegable to the operator by the owner's recorded word; operator proposes | A pull request that changes `runs` in `site.yaml`, for the first run of R1 also the `suspend` line of the gate Job. A run of R0 with act 17 or before it. A run of R1 only after act 39, when the host says that the test VM is gone ([the stops before a run](relay-agent-jobs.md#before-a-run-of-the-gate)) | field: `kubernetes/infra/relay-agent-identity/site.yaml` `probe` | A decision to repeat a gate. A run of R0 that was cut off repeats itself, one of R1 has failed and takes a new `runs.gate`; not while a run of R1 is on. A verdict is never retried into a pass |
| 8 | Merge the pull request that moves the plan commit and the generated site files | Owner; delegable to the operator by the owner's recorded word | Merge `relay-agent/site-values`, with its label `no-automerge` on | workflow: `.gitea/workflows/relay-agent-site-render.yaml` | `main` is protected and nothing here may write to it. A machine that could merge this could merge an approval |
| 9 | Protect the host tier's release tags, so that only the owner can create one, once | Owner; delegable to the operator by the owner's recorded word | `scripts/gitea-owner-op.sh scripts/owner-ops/relay-agent-host-tag-protection.ops --execute`, after a dry run without `--execute`. The way back waits for the owner's own yes: `relay-agent-host-tag-protection-rollback.ops`, and only after the stop that its head names: no host takes releases any more, or the signer's CronJob itself is suspended and no Job of it is active. To suspend its Flux unit is no stop | script: `scripts/gitea-owner-op.sh` `scripts/owner-ops/relay-agent-host-tag-protection.ops` | It needs the forge's admin right. A stored credential that can make the rule can remove it |
| 10 | Merge the pull request that adds the release public key | Owner | Merge `relay-agent/host-release-key` | workflow: `.gitea/workflows/relay-agent-plan-review.yaml` | The hosts will trust what the cluster signs with this key: that trust is given by the owner, not claimed by the signer |
| 11 | Open the two OpenBao logins of the bootstrap for some hours, and close them after acts 12 and 13 | Owner merges; operator proposes | Two pull requests on `bootstrap_login.open_until` of `site.yaml` ([the two logins](relay-agent-bootstrap.md#the-two-logins)). Nobody asks for a token or types one: the run of acts 12 and 13 gets the ten-minute token from the cluster itself, in a container of its own, and hands it to the script | field: `kubernetes/infra/relay-agent-identity/site.yaml` `bootstrap_login` | Something has to vouch for the first write into the vault. A machine that could open these logins by itself would hold the right to write every Proxmox token |
| 12 | Pin the release key on each host, once its fingerprint equals that of the key in OpenBao, and install the pull timer | Owner, as `root@pam`, on each of the three hosts | First `docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm look`, which says `yes` or what is wrong with the kubeconfig. The line for the approval: `docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm archive --commit <full commit id of main>`. Then for each host `docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm dry-run --host <its address> --approved "<the line>" host`, the script's `--dry-run`, and then the same line with `run` for `dry-run`. On the host that runs `bash scripts/relay-agent-owner-bootstrap.sh host`, from the tree of that commit. The order: `ai-node3` (192.168.2.4), then `ai-node1` (192.168.2.2), then `ai-node2` (192.168.2.3). Before each of the last two etcd has all three members healthy and `pvecm status`, which `host` prints near its end, says `Quorate: Yes`. No program checks this: who runs it reads both and puts the output into the comment ([step 3](relay-agent-bootstrap.md#from-another-machine)) | script: `scripts/relay-agent-owner-bootstrap.sh` `host` | The root of trust of the host tier. No credential that is root on a host exists outside it, by design, so nothing else can place the key |
| 13 | Create the store, the automation users, roles, tokens and ACLs. Again when a merge changes the pools, roles or rows of `identity.yaml`, as for [the rights on the template](relay-agent-jobs.md#the-rights-on-the-template), which has a stop of its own | Owner, as `root@pam`, on `ai-node3` | With the line of act 12, or with a new one (`archive` again) when the approval of the forge token was merged after it. A later run always has a new line and the owner's own yes for that one run, and the operator runs it: `docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm dry-run --host 192.168.2.4 --approved "<the line>" identity`, the script's `--dry-run`, and then the same line with `run-identity` for `dry-run`. On the host that runs `bash scripts/relay-agent-owner-bootstrap.sh identity`. The forge token that it needs is made for this run and deleted after it; with `APPROVED` at `False` in `scripts/relay-agent-host-run/forge_token.py` the program refuses all but the dry run ([the runbook](relay-agent-bootstrap.md#from-another-machine)) | script: `scripts/relay-agent-owner-bootstrap.sh` `identity` | It needs `Permissions.Modify` and root on the host's disks, which no automation token may hold |
| 14 | Create the release tag of the host tier | Owner | `python scripts/relay-agent-host-tag-check.py <commit> && scripts/gitea-owner-op.sh scripts/owner-ops/relay-agent-host-tag.ops`, for the next number and that full commit on main; its head has the whole line, and the dry run comes first. The check in front refuses a commit that is not on main or whose own tests did not pass; nothing after it takes a signature back. No check looks for the relay release: before the first tag, `git show <commit>:ansible/relay-agent-vm-image-inputs.yml` has to say `relay_artifact: null`, or it is the case that step 9 of the order allows | workflow: `.gitea/workflows/relay-agent-host-release.yaml` | This is the one act that lets code run as root on a Proxmox host. If a machine did it, a merge alone would be root on three hosts |
| 15 | Approve the SDN plan, which is also its maintenance window | Owner | Read the plan in the pull request `relay-agent/approve-relay-agent-sdn`; merge it | field: `kubernetes/apps/relay-agent-iac/sdn/terraform-sdn.yaml` `approvePlan` | The owner's gate (D24, D25) on a change to every host's network |
| 16 | Approve the template plan | Owner; delegable to the operator by the owner's recorded word | Read the plan in the pull request `relay-agent/approve-relay-agent-template`; merge it | field: `kubernetes/apps/relay-agent-iac/vm/terraform-template.yaml` `approvePlan` | The same gate |
| 17 | Approve the pool plan: the R0 test VM, and later its removal | Owner; delegable to the operator by the owner's recorded word | Read the plan in the pull request `relay-agent/approve-relay-agent-pool`; merge it | field: `kubernetes/apps/relay-agent-iac/vm/terraform-pool.yaml` `approvePlan` | The same gate |
| 18 | Clear an approval after its apply, the same day | Owner; delegable to the operator by the owner's recorded word | Merge the pull request `relay-agent/clear-<workspace>`, or the one pull request that clears all three after the run | script: `scripts/relay_agent_approval.py` `clear` | As row 8. The controller keeps no record that an approval was used, and cannot write to Git |
| 19 | Give owner approval OA3 for the edge tier | Owner | The approval on the edge pull request, which names both halves of the change | field: `kubernetes/edge/hostnames.yaml` `agent_sources` | A decision to let agent VMs reach the hub |
| 20 | Decide to abandon a create that never settled | Owner or operator, at runtime | The hub's admin route, as the relay runbook words it | external: `relay:docs/runbooks/vm-agent.md` `abandon-create` | Whether the VM exists is not known by then. A wrong answer from a machine leaks or destroys a VM |
| 21 | Decide to have a recorded orphan instance destroyed | Owner or operator, at runtime | The hub's admin route, as the relay runbook words it | external: `relay:docs/runbooks/vm-agent.md` `orphans/:orphanId/destroy` | It destroys work that cannot be rebuilt |
| 22 | Trigger a token rotation, once a year | Owner, as `root@pam` | A pull request that changes the token's `token_id`, then `bash scripts/relay-agent-owner-bootstrap.sh rotate <token name>` on `ai-node3`. **It waits**: `scripts/relay_agent_host_run.py` brings the script to a host and does not know `rotate` yet, and nobody brings it there by hand | script: `scripts/relay-agent-owner-bootstrap.sh` `rotate` | As row 13: only root may mint a token |
| 23 | Write a lost state passphrase back, only after the vault was wiped or the document deleted | Owner, with the breakglass login | `docs/runbooks/relay-agent-applier.md`, "A lost state passphrase" | field: `kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml` `generation is closed` | A Job that could replace a missing passphrase would destroy every state written under it |
| 24 | Order the teardown, one stage at a time | Owner merges; operator proposes | The pull requests of [Teardown order](#teardown-order) | field: `kubernetes/apps/relay-agent-iac/teardown/vm/kustomization.yaml` `destroy` | A decision to destroy, and each stage's plan is approved like an apply |
| 25 | Remove the bootstrap's objects at teardown | Owner, as `root@pam` | A new line for the approval as in act 12, then `docker compose -f scripts/relay-agent-host-run/compose.yaml run --rm dry-run --host 192.168.2.4 --approved "<the line>" teardown`, the script's `--dry-run`, and then the same line with `--no-deps run` for `dry-run`, because no token is needed. For each of the two other hosts the same with `--host-only` at the end. On the host that runs `bash scripts/relay-agent-owner-bootstrap.sh teardown` | script: `scripts/relay-agent-owner-bootstrap.sh` `teardown` | As row 13: what only root could create, only root can remove |
| 26 | State that the two state passphrases are recoverable, once, before the first approval | Owner | A pull request that sets `state_encryption.may_generate` of `site.yaml` to false, after a raft snapshot taken since the provision Job's first run was verified off-site and its escrow was test-opened (`docs/runbooks/openbao-recovery.md`, `docs/runbooks/owner-escrow.md`) | field: `kubernetes/infra/relay-agent-identity/site.yaml` `may_generate` | Only the owner can open the escrow. An encryption key that is lost cannot be set anew |
| 27 | Switch the Flux units on. One pull request may hold several: they wait for each other by `dependsOn`, and none has a source before `relay-agent-source` brings it | Owner merges; operator proposes | A pull request that sets `suspend: false`, once the conditions of `docs/runbooks/relay-agent-applier.md` are met and recorded there. With `relay-agent-release` go the two lines of the schedule of `.gitea/workflows/relay-agent-plan-review.yaml`, which are a comment until then; a test refuses one without the other | field: `kubernetes/apps/clusters/ai/relay-agent-iac.yaml` `suspend` | A decision to let the applier hold a credential |
| 28 | Give the word to go on after a stop for heat | Owner merges; operator proposes | A pull request that adds the stop's name to `acknowledged` of the Jobs' settings | field: `kubernetes/apps/relay-agent-jobs/probe-config.yaml` `acknowledged` | The operator's order of 2026-12-25: work never resumes by itself after a stop |
| 29 | Report the public facts again, after the CA certificate or a link network changed | Owner, as `root@pam` | `bash scripts/relay-agent-owner-bootstrap.sh host-facts` on `ai-node3`, while the logins of act 11 are open. **It waits** as act 22 does: `scripts/relay_agent_host_run.py` does not know `host-facts` yet | script: `scripts/relay-agent-owner-bootstrap.sh` `host-facts` | The hosts hold no login to OpenBao, by design |
| 30 | Turn pairing by a commit on (R2), naming who approves a site by merging | Owner merges; operator proposes | The operator runs `python3 scripts/relay_agent_pairing.py approver` with the subject that the hub has for the owner ([The approver](#the-approver)); its two files and the switch are part of [merge C](relay-agent-runtime.md#merge-c-r2-on) | script: `scripts/relay_agent_pairing.py` `approver` | A decision about whose name an approval carries |
| 31 | Approve a VM site, or a change of its key, slots or size | Owner merges; operator proposes | The automation proposes the entry as `relay-agent/site-approval`, with the policy for that key in the same pull request (act 51). Read both and merge it (merge D of [R2](relay-agent-runtime.md#the-merges-of-r2)) | workflow: `.gitea/workflows/relay-agent-pairing-review.yaml` | A decision to let a site run agents of the owner's tenant. A machine that could merge this could approve a site of its own |
| 32 | Put the owner-only paths of this work into the reviewers' policy, before anything is unsuspended | Owner | [The owner's act that fills the list](#the-owners-act-that-fills-the-list): a pull request to `chifor/reviewer-coord` with the lines that the role variable has for `cchifor/ailab` in `policy.json`, the `epoch` unchanged, and the manifest of the final cut beside it. Before it `python3 scripts/relay_agent_final_cut.py compare --manifest <file>` and `live`, after it `compare` | field: `ansible/roles/pr_reviewer/defaults/main.yml` `pr_reviewer_owner_approval_paths_by_repo` | It says who may approve. A machine that could change it could approve everything else |
| 33 | Switch the applier of ADR 0052 on, with its no-op proof | Owner merges; operator runs the steps | `docs/runbooks/tofu-controller.md`, steps 1 to 4. What had to come first is there: the owner has allowed act 43 (2026-12-26). Which of them is typed, and why: [the applier's own installation](relay-agent-applier.md#the-appliers-own-installation) | field: `kubernetes/apps/clusters/ai/tofu-controller.yaml` `suspend` | The registry restarts, which is an outage, and from then on a controller runs that can apply |
| 34 | Pin the public key that the forge signs its merges with, and so choose what the applier believes a commit by | Owner; delegable to the operator by the owner's recorded word | Merge `relay-agent/forge-key` ([condition 8](relay-agent-applier.md#condition-8-the-two-sources)). The pull request that unsuspends the SDN workspace records the eleven conditions, this one with the commit that the cluster verified | script: `scripts/relay_agent_plan_review.py` `FORGE_KEY_BRANCH` | The root of trust of every approval: that trust is given by the owner, not claimed by the forge |
| 35 | Do the reads and the rollout of the edge tier, in its window | Operator, after act 19 | `docs/runbooks/relay-agent-vm-edge-tier.md`, steps 1 to 4. The merge is the apply | field: `docs/runbooks/relay-agent-vm-edge-tier.md` `The rollout` | Three hosts lose the LAN tier at the edge. What they fetch through it has to be judged first |
| 36 | Sign the relay release, before its digest is pinned here | Operator | `docs/runbooks/relay-image-signing.md` | script: `scripts/relay-image-sign.py` `sign` | No CI holds a token that may sign: a signature says that a person looked at the release |
| 37 | Take the template's protection off, to replace a failed or an old build VM, and put it on again | Owner | Merge `relay-agent/template-protection`, which the automation offers in both directions; its plan is approved and cleared like any other. For an image that is only old the automation does not offer to take it off: a pull request by hand does ([the steps](relay-agent-vm-image.md#a-new-image-of-the-same-relay-release)) | script: `scripts/relay_agent_plan_review.py` `PROTECTION_BRANCH` | It is what keeps every plan from destroying the template |
| 38 | Have the image of the R1 gate built, and take its digest from the receipt | Operator, in the relay repository | A run of relay's worker images workflow on `main` for `vm-provider-cli`; what to compare is in [the gate's page](relay-agent-jobs.md#where-the-image-comes-from) | external: `relay:deploy/vm-provider-cli/README.md` `worker-images.yaml` | The receipt is in a private repository that nothing here may read |
| 39 | Judge R0 by its record (its `tools` too, which stop nothing), then take the test VM away; also before a template with a clone is replaced | Owner merges; delegable to the operator by the owner's recorded word; operator proposes | A pull request that sets `test_vm.enabled` of `site.yaml` to false; the pool's plan is then act 17 | field: `kubernetes/infra/relay-agent-identity/site.yaml` `test_vm` | A gate is judged by a person: the record does not hold everything R0 is to show |
| 40 | Set who merges into `main`, whose approvals count there, and on which checks, before the first Proxmox token exists | Owner | The owner operation for the merge rule of `cchifor/ailab` `main` (`docs/runbooks/owner-credentials.md`). Act 13 reads the rule back and creates no token without it ([the rule](relay-agent-bootstrap.md#the-merge-rule-of-main)) | script: `scripts/relay_agent_merge_rule.py` `read` | It takes the credential of a repository admin, which no automation has |
| 41 | Allow the drill of R0: `ai-node3` may take its outer table away once in a run, for up to three minutes, while the test VM runs | Owner merges; operator proposes | A pull request that sets `relay_agent_host_outer_drill` to true, together with act 6 or after it, and before the release tag that carries it (act 14). Also before every later R0 | field: `ansible/host_vars/ai-node3.yml` `relay_agent_host_outer_drill` | A decision to let a VM run for minutes without its filter ([the drill](relay-agent-outer-filter.md#the-drill)). It changes the host's network, with its notice |
| 42 | End the drill after R0, before the first VM that holds a credential | Owner merges; operator proposes | A pull request that sets `relay_agent_host_outer_drill` to false, and the release tag that carries it (act 14) | field: `ansible/host_vars/ai-node3.yml` `relay_agent_host_outer_drill` | As row 41. R0 is judged first (act 39), because a second R0 needs the drill again |
| 43 | Stop one of the two controllers while an approval stands whose clearing cannot merge in time, and start it again after the clearing | Operator, at runtime | The table of [the emergency stop](relay-agent-applier.md#the-emergency-stop), in its order, there and back. It has the one case for it, and when the owner is told. The owner has allowed it (2026-12-26; owner, directly to the operator): "In an emergency the operator may stop the applier's two controllers and start them again after the clearing, and tells you at once." Outside that case nobody touches the controllers by hand | field: `docs/runbooks/relay-agent-applier.md` `The emergency stop` | It is an exception to the rule that nothing is rolled out by hand. Whether a reviewer is only silent is judged by a person |
| 44 | Approve the empty plan of the applier's no-op proof, and close that approval after its apply | Owner; delegable to the operator by the owner's recorded word | `docs/runbooks/tofu-controller.md`, steps 5 to 7. Before the merge that approves, the operator tells the owner, and the comment has the time | field: `kubernetes/apps/tofu-controller-proof/terraform.yaml` `approvePlan` | A proof that judges itself proves nothing |
| 45 | Merge the pull request that records the host release the image is built from | Owner; delegable to the operator by the owner's recorded word | Merge `relay-agent/host-facts` when it changes `image_release_tag` and no other fact. With another fact in it, it is act 5 as well | field: `kubernetes/infra/relay-agent-identity/host-facts.yaml` `image_release_tag` | A decision: which signed release the next image is built from |
| 46 | Delete a signature tag that is not an annotated tag on its release's commit, and re-run the release's run | Operator, at runtime | Only when the red run names exactly this signature tag as refused, and never the release tag. When the release tag was moved after it was signed ([how to see that](#the-release-signature)), the operator stops: that is an incident, both tags stay, and the next number is used. Otherwise, first the record in the release's tracking issue: the run's id and the object id of the tag, which the run prints and `git ls-remote origin refs/tags/<release tag>.sig` shows. Then `git push origin :refs/tags/<release tag>.sig`, the line that the run prints, and "Re-run" of that run. Nothing is signed again, and no key of the owner's is needed: the run takes the signature that the signer in the cluster has published, and pushes it as a tag | workflow: `.gitea/workflows/relay-agent-host-release.yaml` | The run writes that tag once, annotated and on the release's commit. A job that replaced another one would hide that something else wrote it, or that a release tag was moved |
| 47 | Have agents run from the built image, with the VM agent of the same relay release (R2). [A newer agent in the image that stands](relay-agent-runtime.md#an-agent-that-is-newer-than-its-image) comes with act 3 | Owner | Merge the pull request `relay-agent/vm-image` | workflow: `.gitea/workflows/relay-agent-plan-review.yaml` | A decision about what runs with a credential of the hosts |
| 48 | Turn the hub's VM sites on, with the one exception that an agent vouches for its own VM | Owner merges; operator proposes | The three commands of [merge C](relay-agent-runtime.md#merge-c-r2-on), in their order, then one pull request with what they wrote. The last of them, `relay_agent_runtime.py on`, needs the key's public half from the second. For this act it writes the two components of [switch 1](relay-agent-runtime.md#switch-1-the-hubs-side) and their schedule | field: `kubernetes/apps/apps/relay/kustomization.yaml` `components` | The owner accepted that exception for one agent. It is a decision about the live hub. The overlay and the component are both on the owner-only list, and `check` refuses the exception from any other file |
| 49 | Turn the VM agent on | Owner merges; operator proposes | In merge C too: `suspend: false`, once the R1 gate passed | field: `kubernetes/apps/clusters/ai/relay-agent-runtime.yaml` `suspend` | A decision to let a program in the cluster make VMs |
| 50 | Say yes to the public half of the key that signs fleet policies | Owner merges; operator proposes | One PEM block, which `python3 scripts/relay_agent_report.py policy-key --out <file>` reads out of the cluster's report, once a merge has switched the signer on, and merge C takes into the tree (`on --policy-key <file>`) | field: `kubernetes/components/relay-fleet-policy/kustomization.yaml` `policy-public-key.pub` | What this key signs is the owner's policy from then on. The private half is in the vault, and nobody holds it |
| 51 | Decide the fleet policy that names the paired site, and every later one | Owner | Merge `relay-agent/site-approval`, which has the policy in it (merge D), and later `relay-agent/policy-request`. The cluster signs the policy that `main` has, and `relay-agent/fleet-policy` brings the signed file (merge E) | field: `kubernetes/components/relay-fleet-policy/kustomization.yaml` `policy.json` | A decision about what an agent may do, how often and until when |
| 52 | State that the agents of the site have no token limit, because their one model is the estate's own | Owner; operator reads the Router's account back | In merge C too: `no_token_limit: true` in `agent_site`, before the pairing ([No token limit](relay-agent-runtime.md#no-token-limit)) | field: `kubernetes/infra/relay-agent-identity/site.yaml` `no_token_limit` | A decision about money. The Router's accounts are in no repository, so no check here can see that the account behind the model costs nothing |
| 53 | Order one more run of the installer on the same input, when its Job gave up | Owner merges; operator proposes | A pull request that raises `run` of `agent_site` | field: `kubernetes/infra/relay-agent-identity/site.yaml` `run` | Somebody has to have read why it gave up |
| 54 | End a site: revoke its installation at the hub, then take its approval out | Owner, or an administrator of the hub's tenant | [Going back](relay-agent-runtime.md#going-back) | field: `kubernetes/components/relay-vm-site-approvals/approvals.json` `approvals` | A decision to end agents and lose what they did not save |
| 55 | Have the site paired anew, after a restore of the hub, a denied request or a lost key. (A new VM image needs no row: its pull request does it) | Owner merges; operator proposes | A pull request that raises `attempt` of `agent_site` ([Pairing anew](relay-agent-runtime.md#pairing-anew)) | field: `kubernetes/infra/relay-agent-identity/site.yaml` `attempt` | After a restore, somebody has to say that the restored hub is the right one |
| 56 | Switch everything of the VM site off while the hub is down | Owner merges; operator proposes | `python3 scripts/relay_agent_runtime.py off`, then a pull request with what it wrote ([The hub is down](relay-agent-runtime.md#the-hub-is-down)) | script: `scripts/relay_agent_runtime.py` `off` | A decision to leave a running VM to its lease |
| 57 | Pause the VM site, or end its pause | Operator | `python scripts/relay-operator.py call pause-vm-site ...` or `resume-vm-site` ([Pausing the site](relay-agent-runtime.md#pausing-the-site)) | script: `scripts/relay-admin-call.py` `pause-vm-site` | A pause removes the agent that runs, and only a person knows whether it saved its work |
| 58 | Start run 2, which accepts the record of run 1, and end it | Owner merges; operator proposes | Merge E makes the line `components: [recovery]` no comment any more, and the next change after the run makes it a comment again ([Run 2](relay-agent-runtime.md#run-2)) | field: `kubernetes/apps/relay-agent-runtime/kustomization.yaml` `recovery` | A decision to let a program end the VM agent once while it destroys a VM. Whether run 1 passed is judged by a person |

Rows 11 to 13 are the one bootstrap, run once (`docs/runbooks/relay-agent-bootstrap.md`); only row 13 comes again, when a merge
changes `identity.yaml`, and then without row 11 as long as no token is made. Row 11 needs
no login as root in OpenBao. Nobody types a command on a host. The one exception is an
emergency: the outer table is taken off at the host's console ([Rollback](relay-agent-outer-filter.md#rollback)). The only thing that
an act runs there is the bootstrap script, in rows 12, 13, 22, 25 and 29, and `scripts/relay_agent_host_run.py` brings it
there from one approved commit and starts it. It knows `host`, `identity` and `teardown`; rows 22 and 29 wait for it.

Not a human act, although a hand procedure existed for each:

- typing a value a second time: a site value, `apply_nodes`, `plan_commit`, a source commit, a seed or
  image version, a hash of the relay release, the forge's tag pattern, a build attempt;
- reading a site's pairing code and typing it into the hub, once pairing by a commit is on;
- looking up a plan's id or its text on the cluster, checking the notice record or the guards before an
  approval, editing the approval lines;
- a host's preflight and read-back as separate commands: `identity` runs both by itself;
- copying the CA certificate of the Proxmox API, or reading the cluster's link networks;
- copying a digest of a relay release, or the name and digest of the built VM image;
- creating a VM to prove the deadline stop, or taking a layer off a host to see the guard trip;
- raising the ten-minute notice, and the report after a change; arming, checking and cancelling a dead-man timer;
- rendering the outer-filter table; writing a lock file; making a plan;
- signing, or minting, pasting and renewing a signing token; copying the release public key;
- creating a second release tag after the first SDN apply; re-running a cut-off image build;
- copying a Proxmox token; creating a VM, a template, a pool, a role or an ACL; reading a host over SSH;
- deleting the VM agent's pod in run 2, at a moment of some seconds;
- deleting the applier's namespaces with `kubectl` at the end of a teardown.

## The acts in order

From an empty estate to the gate of R1, to one VM agent, and back. A name in backticks in the second column is one merge, as
`scripts/tests/relay_agent_path_of_merges.py` makes it on a scratch copy, and after each of them every test of this work
runs. `scripts/tests/test_relay_agent_automation_index.py` compares the two, and holds that every switch, every approval and
every act of the table above has its place here.

After each merge that moves the plan commit, the automation offers `relay-agent/site-values`, act 8. It is not repeated here.

**The build and R0 are one run.** The approvals of the network, the template and the pool stand until it is over, and one merge clears all three. An approval that stands longer than six hours would also approve a drift plan, so the clearing does not wait for anything else. **R1 comes after it, once the test VM is gone**: the gate refuses to work beside a VM that is neither its own nor the template.

**The relay release may merge by itself, before step 7,** when step 11 is done and every unit that step 13 switches on is still off. That merge
is act 3, and it needs the owner's own yes, as a comment in its pull request before it merges. It merges alone, after every open correction of
this work, and when the runs on `main` of the last of them have ended. What is late holds up the next: the release waits for the corrections,
and step 7 for the release.

This merge says what the agent VMs are built from. It changes the image inputs and the pin of the parity probe in
`kubernetes/apps/relay-agent-jobs/probe-config.yaml`, and no unit that is on by then reads either of them. **It does not roll the hub:** the
hub's release is a pin of its own, in `kubernetes/apps/apps/relay/relay.yaml`. Only when that pin moves too, with this merge or before it, the
operator gives notice ten minutes before the hub rolls, does not roll it while SpecPulse rolls, and has a backup or says "no backup"; and
step 7 waits until the operator has looked at the new hub: the pod, the digest of its image, the schema, `/health` and the connectors.

| Step | What | Acts | What waits for it |
| --- | --- | --- | --- |
| 1 | The decisions | 1, 2, 4 | What is generated from them (`scripts/relay_agent_site.py`): a null value fails the module's plan or the Job that needs it |
| 2 | The owner-only paths in the reviewers' policy, first those of the applier. Then the merge rule of `main`, and after it all of the paths, with the manifest of the final cut: its check refuses without that rule | 32, 40 | Every unsuspend and every approval. The bootstrap of step 8 creates no token without the merge rule |
| 3 | The applier. The owner has allowed the emergency stop (act 43), which had to come first: `the applier and its no-op proof are switched on`, `approve the no-op proof` | 33, 44 | The unit `relay-agent-iac` depends on `tofu-controller` |
| 4 | How the sources are verified: `the forge's key` | 34 | The unit `relay-agent-source`, and with it every other unit of this work; then `relay-agent-iac-sdn`, by the conditions of `docs/runbooks/relay-agent-applier.md` |
| 5 | `the units and the switches of the hosts`: `relay_agent_host_sdn_guard_state`, `relay_agent_host_vnet_dns_state`, `relay_agent_host_outer_filter_state`, `relay_agent_host_outer_drill` and `apply`. The build seed stays `off` | 27, 6, 41 | The unit `relay-agent-source`, and `relay-agent-guards`, `relay-agent-iac` and `relay-agent-release`, of which the last two wait for the guards by `dependsOn`: the provision Job of OpenBao, the signer. The first release of the hosts. `apply_nodes` of the SDN workspace. From this merge on, this one included, every merge into `main` needs an approval that counts, or the source stops until the next signed merge (`docs/runbooks/gitea-merge-signing.md`, "What is signed") |
| 6 | The rule for the release tags | 9 | `.gitea/workflows/relay-agent-host-release.yaml`, which publishes nothing without it. To take the rule away again while a host takes releases, the signer is stopped first, by `suspend: true` in the `spec` of `kubernetes/apps/relay-agent-release/host-signer-cronjob.yaml` ([how to stop it](#which-main-the-signer-means)) |
| 7 | `the release key, and no passphrase any more`: `may_generate`. It closes the approval of the no-op proof too. When the relay release merges by itself, it has merged before this step: that is act 3, with the owner's own yes | 10, 26, 44 | The hosts' pull timers: step 8 pins this key. Every approval: `scripts/relay_agent_approval.py` `check` refuses one while `may_generate` is true |
| 8 | The owner bootstrap on the hosts, between two merges of `open_until`: `the logins of the bootstrap are open`, then `the logins of the bootstrap are closed` | 11, 12, 13 | The pull timers, and the ExternalSecrets of the four tokens |
| 9 | The first release tag, for the hosts alone, on the commit of step 5 or on a later merge commit of `main` that does not have the relay release: `relay_artifact` is null in it. The commit counts and not the hour: the tag may come after the relay release has merged, and still goes on a commit from before it. No check refuses a commit that has the relay release, so whoever makes the tag looks (act 14). Of the merges from before the relay release, the newest one that changes what a host release carries has to be in it. When a correction for the hosts merges only after the relay release, no commit fits any more. The tag then goes on the merge of that correction, with the relay release in it. The hosts do the same with it as with a release without an image, because the build seed is still `off`. But it counts as one with an image: no later release may be without, and step 16 has to wait for the tag of step 14 | 14 | The pull timer of each host. A fault of a host shows now, and not when a plan waits |
| 10 | The edge tier | 19, 35 | The first VM on the agent network: it asks the edge for the hub |
| 11 | The relay release is signed | 36 | The check of the pull request with `relay_artifact`, which verifies that signature |
| 12 | The image of the gate | 38 | `runs.gate_image` |
| 13 | `the relay release, the facts and the workspace units`: `relay_artifact`, `relay_agent_host_build_seed_state`. The relay release may also merge by itself before step 7 (the runbook says when, above the table of this order): then `relay_artifact` is in that merge, act 3 is done and is not asked again, and the rest stays here | 3, 5, 6, 27 | The runners' and the Jobs' TLS to Proxmox, and the plans' refusal of the link networks. The unit `relay-agent-jobs`, with the report of the plans and the change notice: not before, because two of its Jobs mount a token that step 8 makes. Until its first report the runs of `relay-agent-plan-review` end red, and still offer the key and the facts; before this step they say that there can be none. The units `relay-agent-iac-sdn` and `relay-agent-iac-vm`; the second waits until the network is as committed. The first release tag with an image |
| 14 | The second release tag, on that commit | 14 | The build seed on `ai-node3`, and the release that step 16 records |
| 15 | `approve the SDN plan` | 15 | The Terraform object `relay-agent-sdn`, and through it `relay-agent-iac-vm` |
| 16 | `the host release the image is built from`. It must name the tag of step 14 or a later one: an earlier release wrote no build seed. When a tag from before step 13 has the relay release (step 9), the pull request names that one until the host has applied the tag of step 14, and nobody merges it before. When it was merged before all the same, the automation does not offer the later tag: a pull request by hand sets `image_release_tag` to the tag of step 14, before step 17 | 45 | The seed that the build VM names |
| 17 | `approve the template plan` | 16 | The Terraform object `relay-agent-template`; then the CronJob `relay-agent-vm-image-build`, which waits for its VM |
| 18 | `approve the pool plan` | 17, 7 | The Terraform object `relay-agent-pool`; then the CronJob `relay-agent-vm-parity-probe` with `runs.probe`, which starts nothing until the host says that it may be drilled (`drill_not_armed`) |
| 19 | `the three approvals are cleared, and the test VM goes`, within six hours of step 15; then `approve the pool plan: its removal`, `clear the approval of the removal`, and `the drill is over, and the run of the gate`, which has [two stops of its own](relay-agent-jobs.md#before-a-run-of-the-gate) | 39, 18, 17, 42, 7 | The next template: Proxmox replaces none that has a clone. And the Job of `kubernetes/apps/relay-agent-jobs/r1-gate-job.yaml` (R1), which is suspended and has no `runs.gate` before |
| 20 | Only when that build failed, or another relay release is pinned: `the build failed: the template's protection off`, `approve that`, `clear that`, `another host release for the image`, `approve the new build VM`, `clear its approval`, `the template exists: its protection on`, `approve the protection`, `clear the approval of the protection` | 37, 14, 45, 16, 18 | The same Terraform object. With a clone of the template, act 39 comes first |
| 21 | `R2: the hub's release`, a merge like that of [each hub release](relay.md), then `agents run from the built image`: the image of that release. When the image that stands is of an older one, step 20 makes it first | 47 | The unit `relay-agent-runtime`, which is off until R2: its installer starts from these digests |
| 22 | R2, in [five merges](relay-agent-runtime.md#the-merges-of-r2), of which step 21 has the first two. A small one before the third: `R2: the signer of the policy runs`. Then `R2: on`, which refuses without it, and which one revert takes back (`R2: on, taken back by one revert`, `R2: on again`); `R2: approve the site and its policy`; `R2: the signed policy, and run 2`; and with the next change `R2: run 2 is over` | 50, 52, 48, 49, 30, 31, 51, 58 | The units `relay-agent-runtime` and `relay-agent-pairing`, the hub's components, and the Job of run 2. Each policy waits for its signature, which `kubernetes/apps/relay-agent-release/policy-signer-cronjob.yaml` makes ([who signs it](relay-agent-runtime.md#who-signs-the-policy)) |
| 23 | Only when its cause happens: `R2: a later release of the hub`, then `R2: its agent runs from the VM image that stands` when that release has the same guest, and otherwise step 20 and act 47 again; `R2: the site is to be paired anew`, `R2: approve its new key and the policy for it`, `R2: the policy for its new key, signed`; and before the way back, or while the hub is down, `R2: everything of the VM site off` | 3, 47, 55, 54, 56 | The hub, which revokes the old installation; both units and the hub's components |
| 24 | The way back: `teardown: the pool's destroy stage`, `teardown: approve the pool's destroy`, `teardown: clear it`, `teardown: the template's protection off`, `teardown: approve that`, `teardown: clear that`, `teardown: the template's destroy stage`, `teardown: approve the template's destroy`, `teardown: clear the template's destroy`, `teardown: the SDN's destroy stage`, `teardown: approve the SDN's destroy`, `teardown: clear the SDN's destroy` | 24, 17, 16, 15, 18 | The three workspaces, the last one first |
| 25 | `teardown: the hosts' roles absent`, and a release tag for it | 24, 14 | The hosts, by their pull timer |
| 26 | The bootstrap's objects go | 25 | The tokens, before OpenBao forgets who may read them |
| 27 | `teardown: the OpenBao side absent`, `teardown: the namespaces may go`, and last the files | 24 | The provision Job; the garbage collection of Flux |
| any time | When its cause happens | 20, 21, 22, 23, 28, 29, 43, 46, 53, 57 | A create that never settled, an orphan, a rotation, a lost passphrase, a stop for heat, new facts of the hosts, an approval that stands too long, a signature tag that is not the release workflow's; an installer's Job that gave up, work on the VM site |

## The sittings

The steps up to the end of the first run, in the blocks in which an approval is given. `python3 scripts/relay_agent_sitting.py C`
prints the page of one block from this file: its steps, and the exact command or commit of each act. The steps between are the
operator's alone.

| Block | What it is | Steps |
| --- | --- | --- |
| A | The forge signs its merges; the first part of the reviewers' policy; the applier, empty | 4, 2, 3 |
| B | The rest of the policy, the empty proof, the units and the switches of the hosts, the two rules of the forge, the edge | 2, 3, 4, 5, 6, 10 |
| C | The release key, the three hosts, and the first release tag | 7, 8, 9 |
| D | The relay release, the facts and the workspaces, and the second release tag | 13, 14 |
| E | The network plan, and the release that the image is built from | 15, 16 |
| F | The template plan | 17 |
| G | The pool plan, and the run of R0 after it | 18 |
| H | After the run, and the gate | 19 |

## Secret names

Names only. A value never appears in an argument list, a log, a file or this repository.

### OpenBao KV, mount `af` (KV v2)

| Path, field | What | Written by | Read by |
| --- | --- | --- | --- |
| `af/relay-agent-iac/pve-sdn`, `api_token` | T-sdn | The bootstrap script, on a host | Kubernetes-auth role `af-app-relay-agent-iac-sdn` (ServiceAccount `relay-agent-iac-sdn-eso`, namespace `relay-agent-sdn`), into Secret `relay-agent-iac-pve-sdn` |
| `af/relay-agent-iac/pve-vm`, `api_token` | T-vm | The bootstrap script, on a host | Kubernetes-auth role `af-app-relay-agent-iac-vm` (ServiceAccount `relay-agent-iac-vm-eso`, namespace `relay-agent-vm`), into Secret `relay-agent-iac-pve-vm` and the Jobs' memory-backed token file |
| `af/relay-agent-iac/state-encryption-sdn` and `af/relay-agent-iac/state-encryption-vm`, `passphrase` | The state passphrases, one per namespace (ADR 0052) | The provision Job, generated inside OpenBao, only if absent and only until act 26; no person sees one | Secret `relay-agent-iac-state-encryption` in the namespace each is for. Losing one means importing the state again, so they are in the vault's raft snapshots |
| `af/relay-agent-iac/host-facts` | Public facts of the hosts, not a secret ([Host facts](#host-facts)) | The bootstrap script | The release signer, which publishes them |
| `af/relay-agent-vm/provider-test`, `api_token` | The Relay provider's test token | The bootstrap script | The R1 gate Job, through Kubernetes-auth role `af-app-relay-agent-vm-gate` (ServiceAccount `relay-agent-gate-eso`, namespace `relay-agent-gate`, where no module runner is), which reads this path only. Not readable by the applier roles |
| `af/relay-agent-vm/provider`, `api_token` | The Relay provider's runtime token | The bootstrap script | The VM agent, at R2, through Kubernetes-auth role `af-app-relay-vm-agent` (ServiceAccount `relay-vm-agent-eso`, namespace `relay-vm-agent`), which reads this path only. Not readable by the applier roles |

### OpenBao transit, the signers' roles and the two logins of the bootstrap

| Name | What |
| --- | --- |
| Transit key, named by `release.signing_key` of `site.yaml` | ECDSA P-256, not exportable, created by the provision Job. An empty name refuses. Its public key is committed under `docs/keys/` and pinned on each host |
| Kubernetes-auth role and policy `relay-agent-host-signer` | Bound to ServiceAccount `relay-agent-host-signer` of namespace `relay-agent-release` and to nothing else. Update on the key's `sign` path with SHA-256, read on the key, read on the public host facts, nothing more |
| Transit key `relay-fleet-policy` | Ed25519, not exportable, no plaintext backup, no deletion, no renewal by itself, created by the provision Job while there is none. A key of that name with another setting is refused by the setting's name, and never changed. It signs the policy of Relay's agents ([relay-agent-runtime.md](relay-agent-runtime.md#who-signs-the-policy)) |
| Kubernetes-auth role and policy `relay-agent-policy-signer` | Bound to ServiceAccount `relay-agent-policy-signer` of namespace `relay-agent-release` and to an audience of its own. Ten minutes, not renewed, two requests: update on that key's `sign` path, read on the key, nothing more |
| Kubernetes-auth role and policy `relay-agent-iac-bootstrap` | The one bootstrap credential, and the role is there only for the hours of the bootstrap: `bootstrap_login.open_until` of `site.yaml` opens it, and the first run of the provision Job after that time, or after `closed`, takes it away. Bound to the ServiceAccount of that name in `relay-agent-bootstrap` and to an audience of its own. Ten minutes, create and update on the four token paths and the host facts, read on the definitions it checks before it starts (never on a document), asking about itself and ending itself, nothing else |
| Kubernetes-auth role and policy `relay-agent-release-key-read` | Read on the signing key's public half, nothing else, for one request. The same hours, the same way to a token, a ServiceAccount of its own: for `host` of the bootstrap script on the three hosts |

### CI secrets

None. No workflow of this work reads a repository, organisation or runner secret; each uses at most
the job's own forge token, which pushes a branch and opens a pull request; no workflow of this work
merges one. Who can is a rule of the forge, read before the first Proxmox token exists
([relay-agent-bootstrap.md](relay-agent-bootstrap.md), "The merge rule of main"). A test refuses a
workflow that names a secret.

### Kubernetes and the hosts

- `tfstate-*` and `tfplan-*` Secrets, written by the controller, encrypted on the client. The
  readable plan is a ConfigMap; a value a module marks sensitive is hidden in it.
- `openbao-breakglass-token`, which exists already, is used by the provision Job only.
- No SOPS file is added.
- On a host: the release public key, the mirror URL and the tag pattern. No private key, no token.

## Token privileges

Every token is privilege-separated. Each ACL row is set for the user and for its token, without
propagation unless the row says so. The names are those of the Proxmox VE 9.2.2 schema as the relay
provider's README records them (`VM.GuestAgent.Audit`, `FileRead`, `FileWrite` and `Unrestricted`
exist there; there is no `VM.Monitor`). The bootstrap preflight refuses if the host's Administrator
role lacks any name. The rows themselves are data in `identity.yaml`; this page states what they
must be, and `scripts/relay_agent_identity.py` refuses a row outside these forms.

The modules consume the tokens. They create no role, user, token or ACL: that needs
`Permissions.Modify`, which no automation token holds.

### T-vm

The applier's VM work: the template and pool workspaces and the Jobs.

| Path | Privileges |
| --- | --- |
| `/pool/<build pool>` (the build VM, the template, the R0 and R1 test VM; never the agent pool, on which T-vm holds nothing) | `VM.Allocate`, `VM.Clone`, `VM.Audit`, `VM.PowerMgmt`, `VM.Config.Options`, `VM.Config.CPU`, `VM.Config.Memory`, `VM.Config.Disk`, `VM.Config.Network`, `VM.Config.CDROM`, `VM.Config.Cloudinit`, `VM.Config.HWType`, `VM.GuestAgent.Audit`, `VM.GuestAgent.FileWrite`, `Pool.Audit`, and `VM.GuestAgent.FileRead` to read the build and probe results. Build and test VMs hold no secret |
| `/storage/<VM disk storage on ai-node3>` | `Datastore.AllocateSpace`, `Datastore.Audit` |
| `/storage/<image storage>` (a directory storage with `import` and `snippets` content) | `Datastore.AllocateTemplate`, `Datastore.Audit`, and `Datastore.AllocateSpace`: newer Proxmox packages ask for it when a VM names a snippet |
| `/sdn/zones/<zone of ai-node3>`, propagating to its VNet | `SDN.Use`, `SDN.Audit` |
| `/nodes/ai-node3` | `Sys.AccessNetwork`. An addition to the brief's list, to verify: the download-url endpoint asks for it besides `Datastore.AllocateTemplate`. If the owner refuses any `Sys.*` here, the host tier downloads the checksum-pinned image instead and `Datastore.AllocateTemplate` drops out too |

### T-sdn

A separate user, used only by the SDN workspace.

| Path | Privileges |
| --- | --- |
| `/sdn`, propagating | `SDN.Allocate`, `SDN.Audit` |

It has nothing on `/vms`, `/pool`, `/storage` or `/nodes`. An SDN apply does reload networking on every node, but it asks
the token for `SDN.Allocate` alone and does the rest as root. `Sys.Modify` on a node, which an earlier draft gave, would let
the token write that host's network configuration itself.

### The Relay provider's tokens

The runtime tokens: the S19 table of the relay provider's README, with the guest agent's audit right.

| Path | Privileges |
| --- | --- |
| `/pool/<agent pool>` | `VM.Allocate`, `VM.Audit`, `VM.PowerMgmt`, `VM.Config.Options`, `VM.Config.CPU`, `VM.Config.Memory`, `VM.Config.Disk`, `VM.GuestAgent.Audit`, `VM.GuestAgent.FileWrite`, `Pool.Audit`. Never the file read, which is on the build pool only (owner decision D22) |
| `/pool/<build pool>`, for the template. It reaches the build VM and the test VM too, which hold no secret | `VM.Clone`, `VM.Audit` |
| `/storage/<VM disk storage>` | `Datastore.AllocateSpace`, `Datastore.Audit` |
| `/sdn/zones/<zone>/<vnet>` | `SDN.Use` |

### Never, on any of them

No ACL on `/`, `/vms`, `/access`, or `/nodes` beyond the rows above. No
`VM.GuestAgent.Unrestricted`, `VM.Console`, `VM.Migrate`, `Datastore.Allocate`, `Pool.Allocate` or
`Permissions.Modify`, and no `SDN.Allocate` outside T-sdn.

## Teardown order

The reverse of the build. Each step is one merged pull request or one run of the owner's script, and
waits for the one before it. A destroy is offered, approved and cleared like an apply
([Approving a plan](#approving-a-plan)); its pull request says DESTROY.

1. A pull request sets `test_vm.enabled` of `site.yaml` to false (the generated `test_vm_enabled`
   follows); the pool plan destroys the test VM.
2. A pull request points `path` of `kubernetes/apps/clusters/ai/relay-agent-iac-vm.yaml` at its teardown
   overlay (`kubernetes/apps/relay-agent-iac/teardown/vm/kustomization.yaml`), whose stage 1 sets
   destroy on the Terraform object `relay-agent-pool`.
3. A pull request sets `template.protection` to false; then stage 2 of the overlay sets destroy on
   `relay-agent-template`, which removes the build VM or template and the imported image.
4. Stage 3 points `kubernetes/apps/clusters/ai/relay-agent-iac-sdn.yaml` at the other overlay
   (`kubernetes/apps/relay-agent-iac/teardown/sdn/kustomization.yaml`), which sets destroy on
   `relay-agent-sdn`, with the notice and the guard as for an apply. It waits until the destroys of
   stages 1 and 2 are applied: the module does not look for a guest that still names the VNet.
5. A signed host tag whose playbook sets the roles to absent or off, in this order: the deadline
   stop, the VNet dnsmasq (`absent`: `off` leaves its unit and its files), the outer filter (the role
   refuses while anything is attached), the
   seed, the guard.
6. `scripts/relay-agent-owner-bootstrap.sh` `teardown` runs on the hosts (act 25): the tokens,
   users, ACLs, roles, the empty pools and the store, the timer and the pinned key.
7. A pull request sets the absent mode of the provision Job
   (`kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml`), which removes the OpenBao roles,
   policies and paths. Removing the file alone does not undo what it wrote.
8. Stage 4 lifts the protection from the two workspace namespaces, which hold the state
   (`kubernetes/apps/relay-agent-iac/namespaces.yaml`), from the namespace that holds the signer's memory
   (`kubernetes/apps/relay-agent-release/namespace.yaml`), from the three Terraform objects, and from the admission rules
   that guard them
   (`kubernetes/apps/relay-agent-guards/`, `kubernetes/apps/relay-agent-iac/approval-admission.yaml`, and by the render the
   rule in each of the two controller files), in one commit.
9. The Flux files go: `kubernetes/apps/clusters/ai/relay-agent-jobs.yaml`, then the two workspace units with the three
   Terraform objects, and when these are gone
   `kubernetes/apps/clusters/ai/relay-agent-iac.yaml` (Flux then deletes the four namespaces with the
   state in them), then `kubernetes/apps/clusters/ai/relay-agent-release.yaml`, and
   `kubernetes/apps/clusters/ai/relay-agent-guards.yaml` last. The controller of ADR 0052
   (`kubernetes/apps/clusters/ai/tofu-controller.yaml`) is not this work's and stays.

The stages of the overlays are uncommented one at a time and in order; a test refuses a skipped one.
Without stage 4, removing the Flux files leaves the three namespaces, the Terraform objects and every state Secret in place.

Left in place on purpose: the CRD `terraforms.infra.contrib.fluxcd.io`, which Helm never deletes and
which holds no object by then; the packages on the hosts (`dnsmasq-base`, `git`, `ansible-core`), which
another use of a host may depend on; the signing key of the releases unless the absent mode's confirm value names
it; the key of the agents' policy, which the operator removes
([relay-agent-applier.md](relay-agent-applier.md#teardown), step 6); the committed public key under `docs/keys/`; and the forge's tag rule.

## Rotation

| What | How |
| --- | --- |
| A Proxmox token (yearly: `expire_days` of `identity.yaml`) | Human act 22: a pull request with the new `token_id`, then `rotate`. The new token is in OpenBao before the old one is retired |
| The release signing key | One pull request that gives `release.signing_key` a new name, sets `RELAY_AGENT_HOST_SIGNING_KEY_PREVIOUS` in `kubernetes/apps/relay-agent-iac/openbao-provision-job.yaml` to the old one, and deletes the committed public key. The provision Job makes the new key and the automation proposes its public half (act 10). Then act 12 on each host with `--replace-key`. Until a host has run that, its pinned key is not the one `main` pins: it refuses every release and stays on the last one it applied, also when a live input of it changes |
| The key of the agents' policy | Not rotated, and nothing here turns it. A new one is a change of its name in the provision Job and in `scripts/relay_agent_fleet_policy.py`, and then one pull request with its public half and a policy that it signed: nothing here makes that pull request yet |
| The state passphrases | Not rotated: every state would have to be written again. They never leave OpenBao and the runner pods |

If the cluster signs with a key that is not the committed one, the plan-review workflow fails and
proposes nothing, and the release workflow publishes nothing.

## The offline check

```bash
bash scripts/relay-agent-offline-check.sh      # or: just relay-agent-offline-check
```

It reads files. It needs no network and no credential, makes no plan and converges nothing. It
runs every validator's `check` (so a stale generated file fails it), every relay-agent unit test
(`scripts/tests/`), `bash -n` and the behaviour tests of the shell files, a YAML parse, and
`tofu fmt -check` when `tofu` is installed. Every step runs even after a failure. It exits 0 only
when all of them passed, and prints `FAIL` with the step's name otherwise. Without `tofu` the format
step is printed as `SKIP` and counted; `RELAY_AGENT_OFFLINE_CHECK_REQUIRE_TOFU=1` makes that a
failure, which is what `.gitea/workflows/relay-agent-offline-check.yaml` sets: it runs this check on
every pull request and every push to `main` that touches a relay-agent file.

The `justfile` has no apply recipe for the relay-agent host roles. `just relay-agent-offline-check`
is the one recipe; `scripts/tests/test_relay_agent_automation_index.py` fails if an apply recipe
comes back, if a file named on this page is missing, or if a human act above has no object or no
reason.

**The path of merges.** The offline check judges the tree as it is. `python3 scripts/tests/relay_agent_path_of_merges.py`
judges what the tree becomes: on a scratch copy it makes every merge of [the acts in order](#the-acts-in-order), from an
estate where nothing is switched on to the gate of R1 and back, has the automation's own code propose what it proposes in
reality, and runs every test and every generator of this work after each one. A test that is green only while something is
off fails there, and not on `main`. It takes minutes, so `.gitea/workflows/relay-agent-path-of-merges.yaml` runs it, in
parts, when a file of this work changes. `--list` shows the merges, `--only <pattern>` runs one test along the path.

A pull request can also change only files that this work shares with the rest of the repository: `inventory/hosts.yml`,
`ansible/site.yml`, the `justfile`, a Proxmox host's `ansible/host_vars/`, the reviewers' defaults, the hub's
`kubernetes/apps/apps/relay/relay.yaml`, the names at the edge in `kubernetes/edge/hostnames.yaml`. Every merge is still made then,
and the tests run after the last one alone, when it touches no line there

- that has the name `relay_agent` or `relay-agent` (not counted: what the hub calls that way for the repositories, archives, messages
  and orders of all its agents, such as `RELAY_AGENT_GIT_DIR`),
- that stands under a key, a list entry or a recipe with it, or
- that is itself a key, a list entry or a recipe with such a line under it, before the change or after it.

The log of each part begins with `SHORT` or `whole`, and why. A green part that says `SHORT` has tested nothing after the merges
before the last. On the tree as it is, the offline check and `script-tests` run the same tests for the same pull request. A commit
of `main` is always tested whole, and so are a change that the program cannot read and one of a `.gitattributes` file.

**A line beside one with the name counts as one of others**, and that is meant: the `tags` of a play whose `roles` name one of this
work, for example. The merges of the path change only the lines of this work, so such a change is the same after each of them, and
the tests after the last one judge it. And it is the name that counts, not whose line it is. The reviewers' owner-only list has
entries for this work without it, such as `inventory/`: a change of one is tested the short way. The tests that ask whether that list
is complete run after the last merge too, and in the offline check.

## The pages behind this one

| Page | Holds |
| --- | --- |
| `docs/runbooks/relay-agent-applier.md` | The controller, the three Terraform objects, the OpenBao wiring |
| `docs/runbooks/relay-agent-bootstrap.md` | The one-time owner bootstrap |
| `docs/runbooks/relay-agent-host-pull.md` | The host pull, the SDN guard, the build seed |
| `docs/runbooks/relay-agent-jobs.md` | The image build, the parity probe, the R1 gate, the notice |
| `docs/runbooks/relay-agent-sdn.md` | The SDN module: what an apply changes, and what is not proved |
| `docs/runbooks/relay-agent-vnet-dns.md` | DHCP and DNS on a host with a VNet, and which VM has which address |
| `docs/runbooks/relay-agent-outer-filter.md` | The host nftables table |
| `docs/runbooks/relay-agent-vm-proxmox-identity.md` | The identity: tokens, roles, ACLs, the 403 proof |
| `docs/runbooks/relay-agent-vm-image.md` | The image role |
| `docs/runbooks/relay-agent-vm-deadline-stop.md` | The host-side deadline stop |
| `docs/runbooks/relay-agent-vm-edge-tier.md` | The edge change that needs OA3 |
| `docs/runbooks/relay-agent-vm-firewall.md` | The datacenter firewall as code. Not used in the first version: R3 |

## Not proved

Nothing was applied or called to write this. Each row fails closed on the first run, or is named
as a gap.

| Assumption | Settled by |
| --- | --- |
| The API server evaluates the two kinds of admission rule as written: an approval that names another spec, a runner that creates another object | No CEL evaluator is installed offline; the tests hold their shape. The first server-side dry run of the base unit, then the checks of the applier's runbook |
| The controller plans and applies the three modules with the OpenTofu binary, state encryption and the Secret backend | The first plan of the SDN object |
| The privilege lists of T-vm and T-sdn are enough and no wider than needed on 9.2.2 | The bootstrap preflight (names), then the first plan of each object: a 403 names the path |
| `SDN.Use` on the zone path, propagating, reaches the zone's VNet | The first plan of the template object |
| The download-url endpoint needs `Sys.AccessNetwork` on the node | The first plan of the template object |
| The provider imports the cloud image with `import` content and `import_from`, with no SSH block | The first apply of the template object |
| The host downloads the relay release's root filesystem from the registry without a credential, and imports a tar as a raw disk | The first apply of the template object with a pinned release |
| Pairing by a commit: the collector's read, the hub's program in a container on a runner, the hub's answer to an approved site | `scripts/tests/test_relay_agent_pairing.py` offline, against stand-ins for the API, the forge and the hub's program; the first site of R2 |
| The live hub with VM sites on, the installer and the agent | "Not proved" of `docs/runbooks/relay-agent-runtime.md` |
| A host accepts a tag only when it is signed, on `main`, matches the pattern and has a higher sequence | `scripts/tests/test_relay_agent_host_pull.py` offline; the first signed tag on a host |
| The outer table's self-armed dead-man and the SDN guard roll a host back with no person at a console | `scripts/tests/test_relay_agent_sdn_guard.py` offline; the first network-changing run on `ai-node3` |
| The image builds inside the VM from a detached unit while cloud-init is still installed | The first run of the image build |
| The login of the bootstrap can write its five paths and nothing else, for ten minutes | The bootstrap script checks its login before its first change and refuses one it cannot check; never run |
| An approval commit is applied, and nothing else is: the pinned source, the plan id of the pin, the second plan before the apply, the clearing commit | Read in the controller's source at `v0.17.0`, never run; the first approval of the SDN object |
| The readable plan is the ConfigMap `tfplan-default-<name>` with the plan id in the annotation `savedPlan`, and `lastPlannedGeneration` tells whether the object changed after it | Read in the same source. A wrong reading shows no text, and a plan with no text is never offered |
| The job's token may push a branch, open a pull request and post a commit status on this forge | The first run of each workflow; a refusal fails the job and names the call |
| The forge refuses the workflow's own attempt to create a covered tag, with the word "protected" in its answer | The first release: any other answer publishes nothing |
| A CI runner reaches the report on port 30830 of a cluster node | The first scheduled run of the plan review; until then it fails, closed |
| The signer: `git` and `python3` in the pinned image, the egress to the public mirror by name (Cilium `toFQDNs`), OpenBao's login and its transit answer | `scripts/tests/test_relay_agent_host_signer.py` offline, against stand-ins; the first run of the CronJob |
| The host re-converges by itself when its VNet bridge appears or its outer table disappears | `scripts/tests/test_relay_agent_host_pull.py` offline; the first SDN apply on `ai-node3` |
| Flux deletes a namespace whose `prune` annotation was changed from `disabled`, and the Terraform objects in it end while the controller still runs | Read, never run; the first teardown |
| Every unproved point of the older pages still stands | Their own "Not proved" lists, which are kept |

## Open

- **The automation's pull requests start no other workflow by themselves.** Gitea ignores an event whose doer is
  the job's own user (read in its source). The checks of this work run before the push, on exactly
  that tree, and are recorded as a commit status of their own name. That is not a check `main` requires, and no job
  posts one of those names: any account that may write code can post any name, so a posted one proves nothing.
  - *How the required checks start.* `scripts/gitea-owner-merge.sh ... --execute` closes and reopens such a pull request
    once, as `workstation-bot`, and waits for the real results. It does the same for a person's pull request whose last commit
    is the one with the generated files. No new account, no new right, nothing more to type.
    Whoever merges in the browser closes and reopens there. It needs both bots' approval first, like every merge of that tool.
  - *They stay while the proposal does.* When only `main` moves, the head stays, and with it the checks and the reviews. A
    change of the proposal, of a file it touches on `main`, or of the plan's text under the same id is a new commit with none.
  - *An approval is merged only after a fresh plan review.* Between two runs of the plan review (fifteen minutes, and every
    push to `main` that matters) a plan can be replaced, or the job can be down. So the same tool merges a pull request from
    `relay-agent/approve-*` only when the last run succeeded and started at most 20 minutes ago. Until then it waits. Whoever
    merges in the browser compares the time of the last run themselves.
  - *Measured* on 2026-12-26 in a throwaway Gitea 28.4.0: a pull request opened with a job's token had no check; after
    another account with write closed and reopened it, both workflows for pull requests (one with a path filter) were pending
    at the same head, and an approval given before still counted. Closed and reopened with the job's token: no check. Not yet
    seen on this forge, where the first pull request of the automation shows it.
- **An approval has to be cleared by a second merge** (act 18). Another plan of the same pin, made between the
  apply and that merge, for instance after drift on Proxmox, would be applied; for drift on Proxmox the owner accepted the risk (D24).
- **The owner puts the owner-only paths into `policy.json`** ([Who may
  approve](#who-may-approve)): the list in this repository is a copy that no running reviewer reads. The pull
  request that unsuspends the applier comes after that.
- **What is still typed**, and why nothing carries it yet: the registry's restart and the reads of the applier's proof (acts
  33 and 44), the edge's rollout (act 35), the run that builds the gate's image and its digest (act 38), the merge rule of `main`
  (act 40), and the reviewers' policy, which is in another repository (act 32).
- **Decisions that are still null** are listed by `python3 scripts/relay_agent_site.py show` and
  `python3 scripts/relay_agent_identity.py check --complete`.
- **The host's health check does not read the outer table's counters**, which the draft used to
  prove that the table judges no traffic but an agent's (`docs/runbooks/relay-agent-outer-filter.md`,
  "Open").
- **Two attempts of the firewall-bridge pass have no object** (same page). The template's NIC has the
  Proxmox firewall flag, its firewall options and the one group rule, because the relay provider starts
  nothing without them; so every agent VM is behind a bridge of its own, `fwbr<vmid>i0`. With the
  datacenter firewall off they filter nothing. The outer table names those bridges and is the filter.
- **Three of the guard's four conditions have no proof on a real host**
  (`docs/runbooks/relay-agent-vm-deadline-stop.md`, "The D14 success measure"). They belong to a gate of
  R3, which is not written; those three are off before it. The fourth, the outer table, is armed by the
  release that loads the table.
- **The image of the R1 gate is named by hand** (`runs.gate_image` of `site.yaml`). No relay release carries it: a dispatched
  run in the relay repository builds it, and its receipt has the digest (act 38). What would propose it here, and why nothing
  does yet, is in [the gate's page](relay-agent-jobs.md#where-the-image-comes-from). The pull request of the first run also sets `runs.gate` and removes `suspend`
  from the gate Job; the CLI's configuration is generated. The gate refuses an image that lacks a command it
  needs, and names the command.
- **A VM whose Job's pod was killed runs up to eight minutes before the next run looks at the heat**, not
  30 seconds. The alerts cover the time between (`docs/runbooks/relay-agent-jobs.md`, "Who watches a VM"). That is the
  build's VM and the probe's. **A VM of the gate has no next run**: it runs until the host stops it at its deadline, at most
  30 minutes after it was made, and up to three more for the grace and the timer.
- **A replacement of a single resource has no commit form.** The SDN rollback could need
  `-replace` on the applier resource; the controller is not known to offer it.
