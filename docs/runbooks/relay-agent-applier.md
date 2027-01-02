# Relay agent VM applier: two controller instances and three workspaces

The API tier of the VM-per-agent provider (relay issue 1051). An in-cluster, pull-based applier plans
and applies the OpenTofu modules of the provider from merged `main`, with Proxmox tokens it reads from
OpenBao. Nothing in this runbook is done from a workstation and nothing is applied by CI.

**It follows ADR 0052** (`docs/decisions/0052-in-cluster-pull-applier.md`, runbook `docs/runbooks/tofu-controller.md`),
which chose the controller, installs its CRD and proves it with a module that can touch nothing. That is a pull
request of its own and this work depends on it: nothing here installs a second CRD, chart source or proof.

**Status: switched on step by step** ([First install, in order](#first-install-in-order)). A unit is on when its file in
`kubernetes/apps/clusters/ai/` says `suspend: false`. The section [Not proved](#not-proved) lists what the first run has to show.

Index of the whole automation: `docs/runbooks/relay-agent-automation.md`.

## Why an in-cluster applier

The forge is Gitea. It ignores job environments, has no required approvals, lets any branch workflow
name any runner label and read every repository and organisation secret. So:

- no Proxmox credential is a CI secret;
- no Gitea Actions workflow applies anything;
- what is applied is what is merged: the applier reads the public mirror every Flux Kustomization
  reads (branch `main`, no credential), at one commit pinned by a reviewed value
  (`GitRepository relay-agent-iac` in each workspace namespace, both from the one file
  `kubernetes/apps/relay-agent-iac/source/source.yaml`).

## What is installed

| Flux Kustomization | Path | Installs |
| --- | --- | --- |
| `relay-agent-source` (`wait: true`; first of all) | `kubernetes/apps/relay-agent-source` | The verified source that every other unit here reads, and the forge's public key ([below](#condition-8-the-two-sources)) |
| `relay-agent-guards` (`wait: true`; before the rest) | `kubernetes/apps/relay-agent-guards` | The admission guards of the namespaces of this work ([below](#the-guards), each by name) |
| `relay-agent-iac` (`wait: false`; after `relay-agent-guards` and `tofu-controller`) | `kubernetes/apps/relay-agent-iac` | Two pairs of namespaces, a controller instance for each, the runners' rights and networks, the admission rules, the CA certificates, ESO credential delivery, the OpenBao provision Job. **No workspace** |
| `relay-agent-iac-sdn` (after `relay-agent-iac`) | `kubernetes/apps/relay-agent-iac/sdn` | The SDN workspace and its pinned source. Ready only while the workspace is |
| `relay-agent-iac-vm` (after `relay-agent-iac-sdn`) | `kubernetes/apps/relay-agent-iac/vm` | The template and pool workspaces and their pinned source |

All five units were shipped with `suspend: true`, and a reviewed commit switches each one on. The two of the workspaces come last.

| # | Terraform object | Module | Token | Workspace namespace | Its controller |
| --- | --- | --- | --- | --- | --- |
| 1 | `relay-agent-sdn` | `kubernetes/infra/relay-agent-sdn` | T-sdn | `relay-agent-sdn` | `relay-agent-sdn-controller` |
| 2 | `relay-agent-template` | `kubernetes/infra/relay-agent-template` | T-vm | `relay-agent-vm` | `relay-agent-vm-controller` |
| 3 | `relay-agent-pool` | `kubernetes/infra/relay-agent-pool` | T-vm | `relay-agent-vm` | `relay-agent-vm-controller` |

**One pair of namespaces per token** (ADR 0052). The controller may approve a plan, because it may patch the
Terraform object; module code must not. Whoever may create Secrets in a namespace could have a token made for
every ServiceAccount of it, so the two never share one. `controller-sdn.yaml` and `controller-vm.yaml` are
GENERATED from the reviewed files of `kubernetes/apps/tofu-controller/` by `scripts/relay_agent_site.py`: the same
chart and images by digest, the same Roles, admission rule and network policies. They differ in the namespaces, in
the names of the workspaces, and in `crds: Skip`. While the applier's pull request is not in the tree the check
accepts them as committed, and only while all three units are suspended.

What a runner may do: write the state, the plan and the lock of its own workspaces, by name. `create` cannot be
tied to a name by RBAC, so `ValidatingAdmissionPolicy` `<namespace>-creates` does it, and refuses ServiceAccount token
Secrets to everybody. **What it can read**: every Secret of its workspace namespace, which is what it is
handed anyway. The R1 gate's test token has rights in the agent pool, so it is not there but in `relay-agent-gate`, the
gate's own namespace. Nothing else may bring a Secret into the two: the guards refuse every other writer.

What a runner may reach: the Kubernetes API, DNS, the one Proxmox API address, and the four names the provider is
downloaded from (`kubernetes/apps/relay-agent-iac/networkpolicy.yaml`).

## The guards

What runs beside a Proxmox token, and who writes there, is decided in one place:
`kubernetes/apps/relay-agent-guards/guards.yaml`, after the pattern of ADR 0051. It has seven `ValidatingAdmissionPolicy` objects that fail closed. They hold for the seven
namespaces `relay-agent-sdn`, `relay-agent-vm`, the two `-controller` ones, `relay-agent-release`, `relay-agent-gate` and
`relay-agent-bootstrap`, where the two accounts of the bootstrap are and no pod may run, and for `relay-vm-agent`, the VM
agent's own ([below](#the-vm-agents-namespace)).
A second file, `estate.yaml` beside it, has the rules for live parts of the estate.

- **What runs**: only the known workloads, by name, service account and the digest of every image. The list is generated
  from the manifests (`scripts/relay_agent_site.py render`). A pod comes only from the controller of such a workload.
- **Who writes**: ConfigMaps, Roles, RoleBindings, network policies, credential stores, ExternalSecrets, Flux objects and
  Terraform objects come only from the Flux units of this work. A Secret comes from no manifest at all, only from
  External Secrets, the runners, the controllers, Helm, cert-manager, and Velero when it gives back a state.
- **No credential store of the whole cluster** (ClusterSecretStore) reads OpenBao, with any login, or names one of these
  namespaces. Do not remove: the owner's approval rests on it. A
  workload that needs a secret has a SecretStore in its own namespace, as every one in this estate has.
- **What decides an apply** (ADR 0052, condition 7) is among these: `approvePlan`, `suspend`, the source and the pin of a
  workspace. A cluster admin's `kubectl patch` that approves a plan is refused, and so is the controller itself.
- **Nobody**, the operator included, gets a shell, a debug container, a port or a proxy into a pod, or mints a token. One
  exception: the operator asks for a token of the two accounts of the bootstrap, for their one audience and for ten minutes at
  most (`docs/runbooks/relay-agent-bootstrap.md`, "The two logins").
- **Where all of it is read from**: a unit of ours reads the verified source and has no field that rewrites what the source
  says (no `patches`, no `postBuild`, no other identity). None has `force: true` either, so an object that a rule refuses
  stays in the cluster as it is. The source keeps its address, its branch, its check and its one key.
- **A commit reaches all of these**: on a unit of ours, on `tofu-controller` and `tofu-controller-proof`, on the source and on the Secret
  with its key, neither `kustomize.toolkit.fluxcd.io/reconcile` nor `kustomize.toolkit.fluxcd.io/ssa` is admitted, as a label or as
  an annotation, whatever the value and whoever brings it, because Flux leaves an object with such a mark as it is. An object that
  has a mark from before takes no other change of its metadata or its spec until a person takes the mark off. Its controller still
  writes its `status`, so a source with a mark goes on fetching. A unit or the source with a mark can be deleted, but the removal does
  not end before that, because the controller cannot take the finalizer off.
- **A unit is known by a label** that kustomize-controller writes over whatever the manifest says. The one field that could
  forge it, `spec.commonMetadata` of a Flux Kustomization, is refused in the whole cluster, and so is a second unit with
  one of our names.

**What they hold of the live estate** (`estate.yaml`), from the day the unit runs:

- **The service accounts of Flux and of External Secrets** are used by their own Deployments, each by the one that has its name,
  and by nothing else. The rule looks at the account and not at the namespace: a Job of another tenant in `flux-system` with an
  account of its own is admitted. No Secret may hold a token of these accounts, and no credential store may log in with one.
- **No other service account** asks the API server for a token of one of them, or runs a command, attaches or adds a debug
  container in a pod of `flux-system` or `external-secrets` (rule `relay-agent-guard-identities`). No Flux unit and no
  HelmRelease in these two namespaces names one of them as its own account either (`spec.serviceAccountName`). People with
  `kubectl` and kubelets are not held up by it.
- **No ExternalSecret, store or generator of another namespace** names our paths in OpenBao, one of our namespaces or OpenBao's
  breakglass token. None reads the Secrets of the namespace `openbao` through a store of the kind `kubernetes`, and an
  ExternalSecret or a PushSecret in that namespace does not search. A new namespace of this work that has to read one of these paths
  joins the list of this rule (`readers`), in the change that brings the other guards over it; `estate.yaml` says which places.

**They do not stop a repair of Flux.** Installing, upgrading, restarting and scaling Flux and External Secrets, a pod that comes
back after an eviction, a restore by Velero and `kubectl apply` by a person are all admitted. What is refused is another image
or command for one of their Deployments from any other Flux unit, Helm release or service account, an agent's too. If one of
these rules is wrong all the same, delete its binding, as below.

**First, before any credential.** `relay-agent-iac` and `relay-agent-release` depend on the unit `relay-agent-guards`, and
the rest on those two. The OpenBao provision Job is in `relay-agent-iac`, and only it makes the login that the owner
bootstrap needs. So neither a passphrase nor a Proxmox token can exist before the guards do
(`scripts/tests/test_relay_agent_guards.py`, `Order`).

**The admission rule is the control. The test is a tripwire.** `Elsewhere` in the same test reads every YAML and JSON file
of this repository, as parsed values, and refuses one outside these trees that names one of the namespaces. It tells an
honest author early. Whoever can change the manifest can change the test, and it does not see the other repositories that
Flux applies here. It also refuses what would lead past the guards from elsewhere: a workload with an account that they trust,
our paths in OpenBao, the breakglass token outside a closed list of files, a second definition of Flux's root objects or of
External Secrets, a webhook over all objects, a Velero restore, and what no test can read (a remote base, `postBuild`, a patch
by operations that writes an account or a binding).

<a id="the-vm-agents-namespace"></a>
**The VM agent's namespace.** [The VM agent](relay-agent-runtime.md) is not brought by Flux: Relay's installer makes it, from
a pod in the same namespace. So `kubernetes/apps/relay-agent-guards/vm-agent.yaml` has three more policies: for this namespace, for
what the installer makes in the cluster, and for the hub's namespace. They say object by object what that one writer may write.
Together they hold:

- the agent's Deployment: its name and the account of that name, the released digest, argument, mounts and label. No variable, no
  hook, no second container. Each volume shows the ConfigMap, the Secret or the token that is known for it, by kind and name, and
  each mount shows the whole volume;
- the pods of the installer and of run 2 likewise, and each of their containers has its own image. The installer's token goes to
  Relay's installer image alone, and not to the script of this estate that runs beside it;
- the agent's Service: for the agent's pod, inside the cluster;
- each ConfigMap and Secret of the namespace from its one writer. The scripts, the site input and the signed policy come only
  from Flux, the Proxmox token only from External Secrets, the site's keys only from the installer, and `kube-root-ca.crt` only
  from the controller of Kubernetes that publishes it;
- each of the installer's six network policies, for the agent's pod alone: the way out that it opens (the cluster's DNS, the control
  planes, the hub at the edge, Proxmox), with its addresses and ports, and the one way in, from the hub's namespace. The addresses are
  those of the site input (`kubernetes/infra/relay-agent-identity/relay-site-input.json`) and of `KUBERNETES_NODES`. The render writes
  them into the guard, so an address that changes in the inventory changes there in the same pull request;
- in the cluster: no namespace but a control namespace, no binding in it but the agent's, the right to read one namespace's UID, and
  in the hub's namespace one ConfigMap and no certificate. The level `restricted` of the agent's namespace stays, whoever writes it,
  and it is never that of an earlier version.

The objects that the measurement asks about are typed (`agent_objects` in `scripts/relay_agent_guards_measure.py`), and CI compares them
with the digests in `scripts/relay-agent-chart-contract.json`. Those are of the objects that the release's own installer renders, without
what changes with each pairing or release. Seven more the installer writes by itself, three Secrets and four ConfigMaps: the measurement
asks about them by their names. The render needs a checkout of Relay. It was made last on 2 January 2027, from v0.31.3, and its digests
were those of the file ([At each Relay release](relay-agent-runtime.md#at-each-relay-release)). Each binding of these guards says
`[Deny]`, and the tests hold that.

**The lists are asked of the built objects too.** A patch changes an object after its file was read. So the required check
`manifests` builds every path that Flux applies and then asks the same closed lists of the result
(`scripts/relay_agent_built.py`): who is an administrator, who writes Flux objects, who runs with which account, who reads
Secrets. On a workstation with `kustomize` the same class runs with the other tests; without it it is skipped.

The limits of these rules are recorded with the owner and the operator.

**What follows for daily work.**

- `kubectl create job --from=cronjob/...` is refused. A Job starts by its schedule; to run one again, use the change that
  its own runbook names.
- An image changes in Git only. The guards are applied before the workload that needs the new digest. In between, a pod
  that must be started again with the old digest is refused, for the minutes until Flux has applied both.
- Everybody may suspend one of these units, `tofu-controller` and `tofu-controller-proof` included, and nobody can resume it by
  hand. But where the unit's file says `suspend: false`, Flux itself resumes it within about ten minutes, because `flux-system`
  applies that file again; only a unit whose file says `suspend: true` stays off. What lasts is a commit with `suspend: true`.
  A suspended unit does not stop a controller that runs: that is [the emergency stop](#the-emergency-stop).
- A guard, or another admission rule of this work, that a commit takes out of Git stays in the cluster
  (`prune: disabled`). Only stage 4 of the [teardown](#teardown) lets Flux delete it, and a guard that gets another name
  leaves the old one behind.
- When a guard itself is wrong and holds up a repair, a cluster admin deletes its binding
  (`ValidatingAdmissionPolicyBinding`), and Flux puts it back at the next reconcile.

**Measured** on 2027-01-01 against the API server of the cluster's version (v1.35.9), started alone on a workstation with
`scripts/relay_agent_guards_measure.py`: every object of the five trees and every known writer was admitted, and every
case above was refused by a guard that is meant for it. The line `RESULT` at the end of its log has the number of answers, and
how many were not as expected, which has to be 0. The number of answers is not written here: each ExternalSecret that another
application brings changes it.
`.gitea/workflows/relay-agent-guards.yaml` repeats it on a change. The rules on live parts were also run once, on 2026-12-26,
with the real controller manager of that version, kustomize-controller v1.8.5, helm-controller v1.5.5, Flux's committed
manifest and the chart 2.7.0 of External Secrets. The controllers applied the guards and all seven Deployments, upgraded them,
took them back in Git and after an upgrade that failed, and replaced evicted pods and a deleted Deployment. No kubelet and no
pod of External Secrets ran there.

## Conditions before a credentialed workspace

ADR 0052 sets eleven. The pull request that unsuspends `relay-agent-iac-sdn` records each here: a test refuses it while
a row below still says **Open** (`scripts/tests/test_relay_agent_automation_index.py`).

| # | Condition | Here |
| --- | --- | --- |
| 1 | The no-op proof has passed and its evidence is in `docs/runbooks/tofu-controller.md` | Met on 2026-12-28: [what the cluster showed](tofu-controller.md#on-the-cluster-2026-12-28) |
| 2 | The runner's OpenTofu is recent enough, or why it is not exposed | Not exposed, below |
| 3 | Its own pair of namespaces, controller, passphrase, admission and network rules | Met by the manifests. The guards were measured on a local API server ([above](#the-guards)); the cluster has not evaluated the rest |
| 4 | The provider archive has a reviewed path into the runner | The committed `.terraform.lock.hcl` of each module names the archive by hash, `upgradeOnInit: false` keeps `tofu init` to it, and the runner reaches four exact names and nothing else on the internet. Met: the lock files of all three modules are committed, and a test refuses a pin without them |
| 5 | The passphrases are recoverable before the first apply | Met on 2026-12-28, by the owner's act: `state_encryption.may_generate` of `site.yaml` is false ([below](#the-state-passphrases)). The snapshot and the escrow behind it are in `docs/runbooks/owner-escrow.md`, "History" |
| 6 | An approval, an unsuspend and a pin need the owner | Met on 2026-12-28, by act 32 of [the automation](relay-agent-automation.md#human-acts): `policy.json` has the paths of this work, and both reviewers report the digest of the live `policy.json`, read at 14:02Z |
| 7 | Only Flux writes what decides an apply, and never `auto` | Met by `relay-agent-guard-objects` (who: `approvePlan`, `suspend`, the source, the pin and every other field of a Terraform object or a GitRepository) and by `relay-agent-iac-approval` and `relay-agent-iac-approval-pin` (what: also no `force`, no destroy when an object is deleted, and neither of the two marks with which Flux leaves an object as it is), and measured: a cluster admin's `kubectl patch` that approves a plan is refused ([above](#the-guards)) |
| 8 | The source is verified: the workspaces' own, and the one through which the pin and the approval arrive | Met on 2026-12-28: the cluster verified the commit `d40fa73d61db949b90f9840488cf28b8eed0eac6` of `main` with the key `E7B12D4FEF15BC47` ([below](#condition-8-the-two-sources)). A test compares the key |
| 9 | The upstream artifacts are verified | Met on 2026-12-27 by the green run of `.gitea/workflows/relay-agent-applier-upstream.yaml` on the pull request that set `suspend: false` in `kubernetes/apps/clusters/ai/tofu-controller.yaml` (#2837), and on 2026-12-28 again by the one on `main`. It asks the mirror for the three digests, verifies the signature of both images against upstream's release workflow, and compares the chart with upstream's sources at the tag, file by file. **The chart has no signature of upstream's.** In its place stand the pinned digest and that comparison, which trusts the tag as it is on that day |
| 10 | The provision script has run against a real OpenBao | Met by `scripts/tests/test-openbao-relay-agent-iac-provision.sh`, a step of `.gitea/workflows/manifests.yaml`: under the Job's own image and user, without a network, for this work's script and for the controller's. It is green in CI |
| 11 | DNS is no way out | Met by `kubernetes/apps/relay-agent-iac/networkpolicy.yaml`: the runner looks up the four names of the provider and the cluster's own names, and nothing else. **Not proved**: no policy with names has run on this cluster |

**Condition 2.** The runner of v0.17.0 bundles OpenTofu 1.12.1. Read on 2026-12-25 on
[the project's advisory page](https://github.com/opentofu/opentofu/security/advisories). GHSA-9jm2-7fph-28cr was
published on 2026-12-28, the only one after that reading, and was read on 2026-12-31:

- [GHSA-6v8p-grxf-g7q5](https://github.com/opentofu/opentofu/security/advisories/GHSA-6v8p-grxf-g7q5) (fixed in
  1.12.14), [GHSA-3mc8-9hxh-qf8w](https://github.com/opentofu/opentofu/security/advisories/GHSA-3mc8-9hxh-qf8w)
  (fixed in 1.12.15) and
  [GHSA-9jm2-7fph-28cr](https://github.com/opentofu/opentofu/security/advisories/GHSA-9jm2-7fph-28cr) (fixed in
  1.12.16) need a module that `init` installs from somewhere else. The three modules call no `module` at all, and the
  source is a commit of `main`;
- [GHSA-q7j3-v8qv-22vq](https://github.com/opentofu/opentofu/security/advisories/GHSA-q7j3-v8qv-22vq) (fixed in
  1.12.3) reads a file through a crafted Git address of a module: there is none;
- [GHSA-fcgm-g35j-h6rw](https://github.com/opentofu/opentofu/security/advisories/GHSA-fcgm-g35j-h6rw) is in the SSH
  connection of provisioners: there is none;
- [GHSA-vxp5-g6gx-r4j2](https://github.com/opentofu/opentofu/security/advisories/GHSA-vxp5-g6gx-r4j2) and
  [GHSA-22w5-2fxg-vrwx](https://github.com/opentofu/opentofu/security/advisories/GHSA-22w5-2fxg-vrwx) cost memory or
  time when OpenTofu talks to a server an attacker controls, the second one also through the server of the Kubernetes
  state backend. That server is this cluster's own API server. For the provider, the runner reaches the registry and
  the archive's hosts only.

A module that starts to call another one ends this reasoning. The next controller release with a fixed OpenTofu is
taken by ADR 0052's own upgrade rule, and `render` carries it into the two instances.

**The Talos control planes are not applied by this controller.** `kubernetes/infra` (the root module)
has no `Terraform` object and must never get one; `scripts/tests/test_relay_agent_iac_manifests.py`
refuses one anywhere under `kubernetes/apps`.

### Condition 8: the two sources

The applier takes a pin and an approval only from an approved merge. The forge
signs its merges (`docs/runbooks/gitea-merge-signing.md`), and the applier takes `main` only with that signature.

| Source | What it brings | How it is bound |
| --- | --- | --- |
| `GitRepository flux-system/relay-agent-verified` (`kubernetes/apps/relay-agent-source/source.yaml`) | All units of this work but its own: the guards, the Terraform objects with the pin and the approval, the Jobs, the signer | `spec.verify`: the newest commit has a good signature of the one key in `kubernetes/apps/relay-agent-source/forge.asc` |
| `GitRepository relay-agent-iac` in each workspace namespace (`kubernetes/apps/relay-agent-iac/source/source.yaml`) | The modules, at the pin | By the pin. A commit's name is the hash of its content, and it stands in the verified tree. The API server refuses this source without a pin of 40 digits |

**What happens to a commit without the signature.** Flux checks the signature of the newest commit of `main`, at each
fetch. A direct push, a merge that an administrator forced without an approval and a forgery on the mirror have no signature of
the forge. Then:

- this applier stays at the last verified commit: Flux goes on reconciling the units that read the verified source, the guards
  first of all, at that commit. Therefore no unit has a `dependsOn` on `relay-agent-source`, which is not Ready at that time.
  Every other unit of the estate is untouched;
- `RelayAgentSourceUnverified` fires (critical): [When the source stops](#when-the-source-stops);
- with the next approved merge the applier goes on. Who may push to `main` of the forge is the merge rule of `main` (act 40).

**An approval is used once.** Each Terraform object has a number,
`relay-agent-iac/approval-serial`, that goes up with every approval and every clearing. The API server refuses a lower one,
and an approval that changes without a higher one, and an object that is made with an approval in it
(`kubernetes/apps/relay-agent-iac/approval-admission.yaml`). The number is on the object alone, so a commit that drops one of
the three objects leaves it in the cluster (`prune: disabled`). Stage 4 of the [teardown](#teardown) changes that.

**Measured** on 2026-12-26 on a workstation, with source-controller and kustomize-controller 1.8.5 (Flux 2.8.8) on Kubernetes
1.35.9, and commits that Gitea 28.4.0 had merged with the signing settings of `kubernetes/apps/apps/gitea/gitea.yaml`: a merge and a
squash were taken; a direct push, and a commit signed by another key with the same name, were refused with
`InvalidCommitSignature`. A pin that is not on `main` was refused.

The limits of these rules are recorded with the owner and the operator.

The applier's source address follows condition 8's decision on the main source. `relay-agent/forge-key` is not merged before the owner's
answer on what stays open is recorded with the operator.

**Switching it on**, once the forge signs:

1. The automation finds the key and offers `relay-agent/forge-key` (act 34). It writes the key into `forge.asc` and into the
   guards.
2. A pull request sets `suspend: false` in `kubernetes/apps/clusters/ai/relay-agent-source.yaml`. A test refuses it without a
   key. The newest commit of `main` must be a merge that the forge signed. The day of the switch-on is quiet: Flux writes the
   key before the source. If `RelayAgentSourceUnverified` fires all the same, the key is missing, or that merge is not signed
   with it. Look at it at once ([When the source stops](#when-the-source-stops)).
3. The operator reads the condition, and the pull request that unsuspends `relay-agent-iac-sdn` puts the commit and the key's
   last 16 digits into row 8, each in backticks:
   `kubectl --context admin@ai -n flux-system get gitrepository relay-agent-verified -o jsonpath='{.status.conditions[?(@.type=="SourceVerified")].message}'`

### When the source stops

`RelayAgentSourceUnverified`: in the last 15 minutes the source was refused: a commit on the public mirror had no good signature
of the pinned key, or the Secret with the key was missing. After a refused commit is taken away again, the alert can go on until
the next merge.

1. Read first which commit was refused and why: the condition `SourceVerified` of GitRepository `relay-agent-verified` says it
   or, when the commit is already replaced, the log of source-controller. A missing Secret with the key raises the same alert.
   Compare the newest commit of `main` on the forge with the one on the mirror. **If the mirror has a commit that the forge does
   not have, revoke the mirror's credential and tell the operator at once.** Then go on by the operator's word. The one
   exception is a planned repair of a dead forge on the mirror itself (header of
   `kubernetes/apps/clusters/ai/flux-system/gotk-sync.yaml`): this applier waits until the forge merges again.
2. If both have it, look at how it came to `main`. A direct push has no signature, and neither has a merge that was forced
   without an approval. Nothing is broken: the next approved merge starts the source again.
3. If it is an ordinary approved merge, the forge has lost its key or has another one. The log of the Gitea pod's init container
   says `merge key: NOT READY` or names the key (`docs/runbooks/gitea-merge-signing.md`).

`RelayAgentSourceNotReady`: read the Ready condition of the object that the alert names. A suspended source raises it too and
keeps its old Ready condition: look at `spec.suspend`. A suspension by hand ends when the unit `relay-agent-source` applies the file
again, within ten minutes; a longer stop is a commit. The stop that needs no commit is [the emergency stop](#the-emergency-stop), and no
guard refuses it: a controller of the applier stands still, and nothing new of its workspaces is planned or applied. Everything else
goes on, the Jobs of `relay-agent-jobs` and the signer of host releases among it. The owner has allowed that stop for the one case that
it names; in any other case the owner is asked first. After a new key, it is the guard that refuses it: the next section.
`RelayAgentSourceNotChecked`: the object or its `spec.verify` is gone, or the metric's label is.

### Another key of the forge

Planned (`docs/runbooks/gitea-merge-signing.md`, "Another key") or after the loss of the Secret that holds it. The cluster does not believe a new
key because a commit brings it: the guard compares it with the old one, and the guards come through the source that the new key
does not open yet. So one step is an operator's, with the breakglass right of a cluster admin:

1. The forge signs with the new key. The source stops, and the alert fires.
2. The automation offers `relay-agent/forge-key`; its text says `REPLACES`. Compare the fingerprint with the line `merge key:` in
   the log of the Gitea pod's init container, then merge.
3. The operator deletes one binding: `kubectl delete validatingadmissionpolicybinding relay-agent-guard-source`.
4. Flux tries every two minutes to write the new key. Then the source verifies the merge of step 2, and the unit
   `relay-agent-guards` brings the binding back, with the new key in its policy. If the key is refused still, that unit's
   ten-minute repair came first and brought the binding back with the old key: do step 3 once more.

A key that leaked is replaced in the same way, at once and through to step 4.

### The applier's own installation

The controller comes from ADR 0052's change, which is on `main`. Its seven steps are in
`docs/runbooks/tofu-controller.md`. This is who does each, and what could:

| Step there | Today | What carries it |
| --- | --- | --- |
| 1. The registry's allowlist | **Typed**: `just registry` with the restart allowed | Nothing. The restart is an outage of the registry, and the operator picks its window |
| 2. The three digests | Not typed any more | `.gitea/workflows/relay-agent-applier-upstream.yaml`, which also verifies them |
| 3. Unsuspend both units, with the proof's pin | One pull request. The pin, a commit of `main`, is typed | The decision is the owner's. The proposal mechanism could fill in the pin. It would do so once, so it is not built |
| 4. Read the plan, the rights, the admission rule | **Typed**: `kubectl`, reading only | Not the change notice as it is: it may read the three objects of this work and nothing in `tofu-controller-proof`. That would be a wider right, so it is not built |
| 5. Approve, and close the generation of the passphrase | One pull request. The plan's id is typed: `plan-main-` and ten characters of the pin | As step 4: the automation offers only a plan that it has read |
| 6. Read the result | **Typed**: `kubectl`, reading only | As step 4 |
| 7. Close the approval | One pull request, one value | As step 4 |

All of it happens once. The upgrades of the controller repeat steps 2 to 7, by ADR 0052's own rule.

## Inputs

Nothing in this directory is typed. `scripts/relay_agent_site.py` writes it from the files where each
value is decided (`docs/runbooks/relay-agent-automation.md`, "Inputs"), and CI does that for you.

| Generated | What | While its source is null |
| --- | --- | --- |
| `kubernetes/apps/relay-agent-iac/site/site-values.yaml`, `plan_commit` | The commit of `main` the three workspaces plan from | Empty: the API server refuses the modules' source, and `scripts/relay_agent_approval.py check` refuses every approval, so nothing is planned or applied |
| `kubernetes/apps/relay-agent-iac/site/site-values.yaml`, `signing_key_name` | The name of the transit key the host-tier releases are signed with. The in-cluster signer gets the same value | The provision Job refuses before it touches the vault |
| `kubernetes/apps/relay-agent-iac/site/site-values.yaml`, the rest | The Proxmox API endpoint and CIDR, node, build pool, storages, VMIDs, image inputs, profile, `protection`, `test_vm_enabled` | Empty `pve_api_cidr`: the API server refuses the runners' NetworkPolicy and Flux applies nothing of `relay-agent-iac`. Any other empty value: the module refuses the plan |
| `kubernetes/apps/relay-agent-iac/sdn/terraform-sdn.yaml`, `vars.apply_nodes` | The hosts with `apply: true` in `kubernetes/infra/relay-agent-sdn/vnets.yaml` | The module's guard fails the plan unless the two agree |
| The annotation `relay-agent-iac/spec-sha256` of each Terraform object | The hash of its pin and its spec: what tells the waiting plan was made from the committed spec | It is never empty |

`site-values.yaml` is a `config.kubernetes.io/local-config` object: it is never applied. The
replacements of `kubernetes/apps/relay-agent-iac/kustomization.yaml` copy each value into the inline
`vars` of the Terraform objects, so a changed value is a changed object in the same commit and the
controller re-plans at once. `plan_commit` goes into the GitRepository instead.

**The modules come from the pin; the Terraform objects come from the head of `main`.** A change that
needs both, such as `vnets.yaml` with `apply_nodes`, lands in one commit, and the automation's next pull
request (`relay-agent/site-values`) moves `plan_commit` to it. Between the two, the module of the old pin
refuses the plan, because its preconditions compare the two.

A commit that changes one of the six inputs of the provision Job changes the
annotations `relay-agent-iac/provision-*` of the Job's pod template (kustomize replacements), so Flux
replaces the Job and it runs at once. So does a commit that changes its script: the annotation
`checksum/provision-script` is the script's hash, and the pod runs no other script than that one.
The pod takes the six inputs from the same annotations, so script and inputs are always of one commit.

## First install, in order

1. ADR 0052's pull request is merged, its controller runs and its no-op proof has passed.
2. This work is merged. Nothing happens: every unit is suspended at that time.
3. The forge's key is pinned ([condition 8](#condition-8-the-two-sources)). Then one pull request unsuspends the four units that
   the bootstrap needs: `relay-agent-source`, from which the other three are read, `relay-agent-guards`, and the two that wait for the
   guards, `relay-agent-iac` and `relay-agent-release`. The provision Job
   creates, in OpenBao: the read policies and Kubernetes-auth roles (SDN, VM, and the R1 gate's,
   which reads the provider's test token only), the release signer's policy and Kubernetes-auth role,
   the two policies of the bootstrap, whose logins it makes later, for the hours of the bootstrap
   (`docs/runbooks/relay-agent-bootstrap.md`, "The two logins"), the transit key, and the two state passphrases. The unit of
   the release brings the two accounts that step 4 logs in with, and the signer whose key step 4 pins.
4. The owner runs the one-time bootstrap (`docs/runbooks/relay-agent-bootstrap.md`), which writes T-sdn
   and T-vm to OpenBao. The two token ExternalSecrets become Ready.
5. The owner records that the passphrases are recoverable ([below](#the-state-passphrases)).
6. One pull request unsuspends the other three units, with the conditions above recorded: `relay-agent-jobs`, whose change
   notice reports the waiting plans, `relay-agent-iac-sdn` and `relay-agent-iac-vm`. Without that report nothing is offered
   for approval.
7. The controller plans workspace 1. From here on, each apply is one approval pull request.
8. Once the SDN is applied, `relay-agent-iac-vm` follows without another commit. Until then its `dependsOn` holds it: it waits for
   `relay-agent-iac-sdn` to be Ready, and the health check of that unit reads the Terraform object of the SDN, which is not Ready
   while its plan waits or has failed. As long as the first plan waits, `kubectl --context admin@ai -n relay-agent-vm get terraform`
   finds no object.

Until step 4 the token ExternalSecrets are not-Ready and no runner pod can be handed a token. That is
the honest state, not a fault.

In step 3 the signer does not wait for the provision Job. It runs every five minutes, and a run that comes before the Job has made its
role and the key fails at the login. That failed Job stays for up to a day, and `KubeJobFailed` reports it. It is right when the provision
Job is complete and a later run of the signer has succeeded.

## The state passphrases

One document per workspace namespace, `af/relay-agent-iac/state-encryption-sdn` and `-vm`, generated inside OpenBao by
the provision Job. An encryption key cannot be set anew: a passphrase that is lost takes the states with it, and a
new one would replace the last copy of the old one, which is the rendered Secret.

So generation is open only at the start. The owner closes it, for good, by a pull request that sets
`state_encryption.may_generate` of `site.yaml` to false, and that pull request says two things nobody else can know: a
nightly raft snapshot taken after the Job's first run is verified off-site (`docs/runbooks/openbao-recovery.md`), and the
escrow it is encrypted to was test-opened (`docs/runbooks/owner-escrow.md`). **While it is open no plan is offered
and no approval passes the check.** From then on the Job refuses at a missing document.

### A lost state passphrase

The Job's log says `REFUSING: af/relay-agent-iac/state-encryption-<unit> is missing and generation is closed`. The vault
was wiped or the document deleted. The old value still exists twice:

1. in the rendered Secret `relay-agent-iac-state-encryption` of that workspace namespace (key `TF_ENCRYPTION`, the
   `passphrase` line): ESO keeps it, and has nothing to refresh it from. The Secret is not in Velero;
2. in the last raft snapshot (`docs/runbooks/openbao-recovery.md`), which is the only one left when the Secret is gone.

The owner writes it back with the breakglass login, from a pipe and never as an argument:
`bao kv put -cas=0 -mount=af relay-agent-iac/state-encryption-<unit> passphrase=-`. `-cas=0` refuses if a document
exists by then. The Job's next run passes. **Never set `may_generate` to true again to get past the refusal**: the
next refresh of the ExternalSecret would overwrite the last copy in the cluster. `scripts/relay_agent_site.py check`
refuses it from the Git history, a revert of the closing commit included.

## Approving a plan

Gitea has no environment gate, so the approval is a merged pull request of three lines. The automation
writes and opens it, with the plan in its description; what the reviewer sees and does is in
`docs/runbooks/relay-agent-automation.md`, "Approving a plan". This section is why it is built so.

1. A reviewed commit moves `plan_commit`, or changes a workspace's own spec (a site value,
   `apply_nodes`, the teardown overlay). The controller plans in a runner pod and stores the plan
   (Secret `tfplan-default-<name>`, encrypted client-side) and its readable form (ConfigMap of the same
   name, `storeReadablePlan: human`).
2. The change-notice CronJob copies the readable plan, its id and the object's `spec-sha256` into the
   report, and `.gitea/workflows/relay-agent-plan-review.yaml` puts them in a pull request.
3. That pull request's change is what `scripts/relay_agent_approval.py approve <workspace>` writes:
   `approvePlan`, the annotation `relay-agent-iac/approved-spec-sha256` and the number
   `relay-agent-iac/approval-serial`, one higher. The plan id is
   `plan-main-<first 10 hex of the pin>`: it is computed from Git and must equal the id the cluster
   reports. Merging it is the approval. It carries the label `no-automerge`, which the review bots never merge.
4. The controller plans once more and applies only if that plan carries the approved id.
5. When no plan waits any more, the automation opens a second pull request that empties the approval and raises the number.
   **It must merge before the next interval plan of the object (six hours).**
6. **After each clearing, read in the cluster that it has arrived.** For the network `NS` and `OBJECT` are `relay-agent-sdn`, and
   `UNIT` is `relay-agent-iac-sdn`. For the template and the pool `NS` is `relay-agent-vm`, `OBJECT` is `relay-agent-template` or
   `relay-agent-pool`, and `UNIT` is `relay-agent-iac-vm`.

   ```bash
   kubectl --context admin@ai -n $NS get terraform $OBJECT -o jsonpath='[{.spec.approvePlan}] {.metadata.annotations} {.metadata.labels}{"\n"}'
   kubectl --context admin@ai -n flux-system get kustomization $UNIT -o jsonpath='[{.spec.suspend}] {.metadata.annotations} {.metadata.labels}{"\n"}'
   ```

   Right is `[]` in the first line and `[false]` in the second, and in neither of them `kustomize.toolkit.fluxcd.io/reconcile` or
   `kustomize.toolkit.fluxcd.io/ssa`. Flux needs some minutes after the merge. As long as it is not right, the approval counts as
   standing: the Ready condition of the unit says what holds it up, and a suspension by hand ends within ten minutes
   ([The guards](#the-guards)).

Why step 5 is not optional: every plan made at one pin has the same id, whatever it contains. An
approval left in place approves the next drift plan, and the next plan after a site value changes,
with nobody reading it. Four things hold the line:

- `scripts/relay_agent_approval.py check` (run by the offline check, the unit test and CI) refuses a
  tree in which the pin or a workspace's rendered spec changed under a standing approval: the
  annotation is the SHA-256 of both, so a later change cannot ride on an old approval;
- the same check refuses an `approvePlan` that is not the id of a plan at the pin, and any approval
  while the pin is empty or a state passphrase may still be generated;
- the API server refuses an object whose approval names another spec than its own
  (`kubernetes/apps/relay-agent-iac/approval-admission.yaml`), so a spec that was merged just before an approval is not
  applied unread, whatever `main` holds. The same rule holds an approval commit to nothing else: while an approval stands,
  the spec without `approvePlan`, and `spec-sha256`, are the ones that the cluster already had. A commit that changes a value
  or moves the pin and approves in one step is refused, and so are two commits that reach Flux together. The pin is in
  another object, so a second rule of that file compares a new approval with the pin that the workspace's source has in the
  cluster. Then the unit reports the refusal until the approval is cleared; the clearing may bring the new spec, the
  controller plans it, and that plan is read. The first rule also refuses an approval that was used before
  ([condition 8](#condition-8-the-two-sources)), and the two marks with which Flux leaves an object as it is,
  `kustomize.toolkit.fluxcd.io/reconcile` and `kustomize.toolkit.fluxcd.io/ssa`, as a label or as an annotation: neither can
  hold a clearing back. [The emergency stop](#the-emergency-stop) sets the first one on two other objects, and that stays
  possible. It is measured with [the guards](#the-guards);
- the change-notice CronJob lists an approval that outlived its plan in the ConfigMap
  `relay-agent-change-notice` (`approvals_to_clear`).

What none of them covers is another plan of the same pin, made between the apply and the clearing commit,
for instance after drift on Proxmox: it is applied. Six hours is the window; clear the approval as soon as the apply is
reported. When the clearing cannot merge in time, there is [the emergency stop](#the-emergency-stop).

Why the source is pinned: with a source that follows the head of `main`, the approval commit itself
moves the revision. The controller drops a pending plan whose revision moved while it was not yet
approved, and plans again under an id the merged approval does not name. Nothing could be approved.
With the pin, an approval commit does not move the planned revision.

`approvePlan` is never `auto`; the test refuses any value other than empty or one plan id. A destroy
is approved in the teardown overlay with `approve --teardown <workspace>`: the id of a destroy plan
is the id of the apply plan of the same pin, and the annotation, which covers `destroy`, is what
tells them apart.

A plan of the SDN workspace changes host networking when applied: an SDN apply reloads networking on
every Proxmox host. Its approval is not even offered until the change-notice CronJob
(`kubernetes/apps/relay-agent-jobs`) has raised the 10-minute notice (the alert `HostNetworkChange`), the ten minutes
are over and every host's SDN guard is ready (`docs/runbooks/relay-agent-sdn.md`).

### The emergency stop

**For one case only:** five and a half hours after an approval merged, its clearing has still not merged, and only because a review
bot does not answer. Half an hour later the controller plans again under the approval that still stands. The stop may begin earlier
when the router shows that the account of this bot is used up and does not reset within the next six hours (the operator's ruling).
Whether there is a stop at all stays the owner's word:

**The owner has allowed it** (2026-12-26; owner, directly to the operator): "In an emergency the operator may stop the applier's two
controllers and start them again after the clearing, and tells you at once." So the operator does the stop when the case comes (act 43
of [the automation](relay-agent-automation.md#human-acts)). Outside this case nobody touches the controllers by hand, and every other
act on the applier keeps its own approval. The stop is an exception to the rule that nothing is rolled out by hand. It starts nothing
and changes no version. Before the first command, a comment in the pull request of the clearing says which approval stands and that this
controller stops until the clearing has merged. The time of each step goes into the same place.

`NS` is `relay-agent-sdn-controller` for the network, `relay-agent-vm-controller` for the template and the pool.
`NOTE` is `kustomize.toolkit.fluxcd.io/reconcile`.

| | Run | Right is |
| --- | --- | --- |
| 1 | `kubectl --context admin@ai -n $NS annotate helmrelease/tofu-controller ocirepository/tofu-controller-chart $NOTE=disabled --overwrite` | Both `annotated` |
| 2 | `kubectl --context admin@ai -n $NS scale deployment/tofu-controller --replicas=0` | `scaled` |
| 3 | `kubectl --context admin@ai -n $NS get deployment,pod` | `0/0`, and no pod. A run that has begun gets up to four minutes to end |
| 4 | **Tell the owner at once** | |
| 5 | Step 3 once more, one hour later: by then helm-controller has looked at the release again | `0/0` |
| 6 | Step 3 again 13 hours after the stop, because the chart's source has an interval of 12 hours; then every morning and every evening until the clearing has merged | `0/0` |

From 30 minutes after the stop until the way back is done, the alert `RelayAgentControllerStopped` reminds of it: on the operators'
stream at any hour, and on the owner's phone every four hours from 06:00 to 20:00 UTC. That is right during every stop, and nobody
silences it. It also fires when nothing says how many replicas a controller wants while the applier is switched on: its text says
where to look then.

**The way back**, once the clearing has merged and `approvePlan` of the object is empty in the cluster, in this order:

| | Run | Right is |
| --- | --- | --- |
| 1 | `kubectl --context admin@ai -n $NS scale deployment/tofu-controller --replicas=1` | `1/1` after a moment |
| 2 | `kubectl --context admin@ai -n $NS annotate helmrelease/tofu-controller ocirepository/tofu-controller-chart $NOTE-` | Both `annotated` |

Why it holds: only a Helm upgrade brings the replica back. The two annotations keep Flux from changing the release and its chart, the
chart is named by its digest, and the release has no drift detection. The last two are held by a test
(`scripts/tests/test_relay_agent_iac_manifests.py`). helm-controller itself does not know the annotation: it goes on looking at the
release every hour, and finds nothing to change. While the stop lasts nobody forces the release (`flux reconcile helmrelease
--force`). [The guards](#the-guards) refuse `suspend` on the HelmRelease and any other change of the Deployment by hand.

**If the replica comes back all the same**, scale to 0 again and tell the owner. To let a person suspend the release would be a change
of the guards, and that is the owner's decision.

## R0 through this controller

1. Workspaces 1 and 2 are applied; the image-build Job has published ConfigMap `relay-agent-vm-image`
   in `relay-agent-vm`. Until then the ConfigMap exists and is empty, the pool workspace plans, and
   its module refuses the plan for the two missing variables (`template_vmid`, `image_digest`): the
   object shows a failed plan, not a pending one, and there is nothing to approve.
2. `test_vm.enabled` of `site.yaml` is true. Approve the pool plan: one linked clone, in the **build**
   pool. Merge the clearing pull request when it is applied.
3. The parity-probe CronJob finds the test VM, probes it, stores its JSON results and powers it off
   (`docs/runbooks/relay-agent-jobs.md`).
4. A pull request sets `test_vm.enabled` to false. Approve the plan: it destroys the test VM. The id is
   the one of step 2 (the pin did not move); the annotation differs, so the first approval could not
   have carried over.

## Secrets: names only

| Where | Name | Holds | Written by | Read by |
| --- | --- | --- | --- | --- |
| OpenBao KV `af` | `relay-agent-iac/pve-sdn`, field `api_token` | T-sdn | owner bootstrap script | role `af-app-relay-agent-iac-sdn` (ServiceAccount `relay-agent-iac-sdn-eso`, namespace `relay-agent-sdn`) |
| OpenBao KV `af` | `relay-agent-iac/pve-vm`, field `api_token` | T-vm | owner bootstrap script | role `af-app-relay-agent-iac-vm` (ServiceAccount `relay-agent-iac-vm-eso`, namespace `relay-agent-vm`) |
| OpenBao KV `af` | `relay-agent-iac/state-encryption-sdn` and `-vm`, field `passphrase` | state passphrase, one per namespace | provision Job, generated inside OpenBao, once | the role of that namespace |
| OpenBao KV `af` | `relay-agent-iac/host-facts` | public facts of the hosts, not a secret | owner bootstrap script | role `relay-agent-host-signer` |
| OpenBao policy, and Kubernetes-auth role for the hours of the bootstrap, until the provision Job takes it away | `relay-agent-iac-bootstrap` | the ten-minute login that writes the four tokens and the host facts | provision Job | ServiceAccount of that name, namespace `relay-agent-bootstrap`: a ten-minute token for the bootstrap script |
| OpenBao policy, and Kubernetes-auth role for the same hours | `relay-agent-release-key-read` | read on the public half of the release key, one request | provision Job | ServiceAccount of that name, the same way, for `host` of the bootstrap script |
| OpenBao transit | key named by `RELAY_AGENT_HOST_SIGNING_KEY`; policy and Kubernetes-auth role `relay-agent-host-signer` | host release signing | provision Job | ServiceAccount `relay-agent-host-signer`, namespace `relay-agent-release` |
| OpenBao transit | key `relay-fleet-policy`; policy and Kubernetes-auth role `relay-agent-policy-signer` | the signature of the policy of Relay's agents ([relay-agent-runtime.md](relay-agent-runtime.md#who-signs-the-policy)) | provision Job | ServiceAccount `relay-agent-policy-signer`, namespace `relay-agent-release`: ten minutes, two requests |
| Kubernetes | `relay-agent-iac-pve-sdn`, `relay-agent-iac-pve-vm` | the tokens, key `pve_api_token` | ESO | the Terraform objects (`varsFrom`) |
| Kubernetes | `relay-agent-iac-state-encryption` (both workspace namespaces) | `TF_ENCRYPTION` | ESO | runner pods (environment) |
| Kubernetes | `tfstate-default-<name>`, `tfplan-default-<name>` | state and plan, encrypted client-side | runner pods | runner pods |

Every ESO-rendered Secret carries `velero.io/exclude-from-backup: "true"`. The state Secrets do not:
they are encrypted and are meant to be in backups. The passphrase that opens them is only in the
vault's raft snapshots; losing it means importing every state again.

No Proxmox token is a CI secret, a SOPS file, or anything in Git.

### How the token reaches OpenTofu

Not as an environment variable `TF_VAR_pve_api_token`. The runner drives OpenTofu through
terraform-exec, which refuses a process environment that carries `TF_VAR_*`
(`tfexec.ProhibitedEnv`), so a runner pod with that variable fails every run. The controller's own
mechanism is `spec.varsFrom`: it writes the variables to `generated.auto.tfvars.json` in the runner's
working directory. That directory comes from `os.TempDir()`, so each Terraform object sets `TMPDIR` to a
memory-backed `emptyDir`: the one file that holds the token exists in the pod's RAM for the minutes of a
run and never on a node's disk. The modules are unchanged: they declare `pve_api_token` and nothing
about the executor.

## What was read, not run

These decide the manifests. They were read in the sources of tofu-controller at tag `v0.17.0` and of
terraform-exec, on 2026-12-25; none was exercised.

| Fact | Where |
| --- | --- |
| The runner image carries OpenTofu 1.12.1, not Terraform | `runner.Dockerfile` |
| `TF_VAR_*` in the runner's environment fails `SetEnv` | `runner/session_handlers.go`, terraform-exec `tfexec/cmd.go` |
| The working directory is under `os.TempDir()` | `runner/server.go` |
| One environment for init, plan and apply: `SetEnv` runs once, before `Init`. So the runner keeps the public CAs that `tofu init` needs, beside the hosts' CA | `controllers/setup.go`, `runner/session_handlers.go` |
| The backend is written as `backend_override.tf`, so a module's `backend "local"` is replaced | `runner/workspace.go`, `controllers/setup.go` |
| A ConfigMap value always reaches a module as a string | `runner/vars.go`, `utils/json_encode_bytes.go` |
| An allowance of port 53 without names, beside one with names, allows every name; `**.` at the head of a pattern is any depth | Cilium v1.19.8, `pkg/policy/rule.go` (`appendL7WildcardRule`), `pkg/fqdn/matchpattern/matchpattern.go` |
| A pending plan is dropped when the source revision changes, or the object's generation changes, and it is not approved. "Approved" is `approvePlan` equal to the pending id or a prefix of it | `controllers/prerequisites.go` (`invalidateStalePlan`), `controllers/apply.go` (`shouldApply`) |
| Before an apply the controller plans again and applies only if the new plan is still approved | `controllers/pipeline.go` (`needsApprovalRecheck`) |
| A key that a `varsFrom` ConfigMap does not have is skipped, not an error | `runner/vars.go` |
| A dependency must be Ready at the same source revision; cross-namespace needs `--allow-cross-namespace-refs`, which is off | `controllers/prerequisites.go` |
| An object is Ready after an apply and after a plan without changes, not Ready while a plan waits or after an error | `api/v1alpha2/terraform_types.go` |
| Deleting an object starts a runner once more, to finalize its Secrets; an object that another one depends on waits until that one is gone (read on 2026-12-27) | `controllers/finalize.go` |
| `tofu init` upgrades providers unless `upgradeOnInit` is false | `api/v1alpha2/terraform_types.go` (`upgradeOnInit`, default true) |
| The plan id is `plan-<branch>-<10 hex of the source revision>`, so it is the same for every plan of one revision | `api/planid` |
| Flux's `allow-egress` policy admits only `flux-system` pods to the source-controller | `kubernetes/apps/clusters/ai/flux-system/gotk-components.yaml` |

The chart, its two images and their digests are ADR 0052's.

## Not proved

The first run has to show each of these; each fails closed if it is wrong.

- The two instances install and become Ready next to the one of the no-op proof.
- The admission rules (`relay-agent-iac-approval`, `relay-agent-iac-approval-pin`, `relay-agent-sdn-creates`,
  `relay-agent-vm-creates`) are evaluated in the cluster as written. The first two were measured on a local API server
  ([above](#the-guards)). The `creates` rule ran for the proof's workspace, on a local API server (ADR 0052's runbook); with two
  workspace names it has not.
- The health check of `relay-agent-iac-sdn` reads the Terraform object's Ready condition as described.
- The runner fetches the provider through Cilium `toFQDNs`. No policy in this repository uses `toFQDNs`
  yet; if Cilium's DNS proxy is not enabled, `tofu init` fails and no plan runs. The four names
  (`registry.opentofu.org`, `github.com`, `objects.githubusercontent.com`,
  `release-assets.githubusercontent.com`) are the expected download path of `bpg/proxmox`, not a
  measured one.
- A memory-backed working directory executes the provider binary and holds the checkout and the
  provider within `sizeLimit: 768Mi`.
- `TF_ENCRYPTION` with `enforced = true` works through the controller: plan stored, shown readable,
  applied from the stored file; outputs and inventory read.
- `spec.vars` string values convert to the modules' `number` and `bool` types.
- `bao kv put` by a token of the bootstrap policy (`create`, `update` on the data path only, no
  `default` policy): the CLI's mount preflight may need more. If it does, the bootstrap script writes
  the raw `af/data/...` path instead.
- Flux's kustomize-controller builds the teardown overlay (files above the overlay's root).
- The `ignore` rules of the modules' source leave the four module directories only in its artifact. That `ref.branch` with
  `ref.commit` fetches the pinned commit was measured, from a local mirror. A wrong reading fails closed: no artifact, no plan.
- That the two alerts of the verified source reach somebody. That the forge signs there and that the public mirror has the
  signature is in row 8 of [the conditions](#conditions-before-a-credentialed-workspace).
- The whole approval sequence, on a live controller: plan at the pin, approval commit, the second
  plan, the apply, the clearing commit, and that no plan is applied in between. It was derived from
  the controller's source. The no-op proof went through it once, with a controller of its own
  ([what the cluster showed](tofu-controller.md#on-the-cluster-2026-12-28)); the two controllers here have not.

## Open items for the owner

1. **The conditions of ADR 0052** are recorded above, and none is open since the rule of condition 7 refuses
   the two marks of Flux too. What the first run still has to show is in [Not proved](#not-proved).
2. **Who may merge an approval.** The paths of this work are in `policy.json` of `chifor/reviewer-coord` since 2026-12-28
   (`docs/runbooks/relay-agent-automation.md`, "Who may approve"). That is condition 6 of ADR 0052 too, for these paths.
3. **An approval must be cleared by a second merge** within the object's interval (six hours),
   see [Approving a plan](#approving-a-plan). The automation opens that pull request; the controller
   itself cannot write to Git. Unrelated commits to `main` no longer re-plan anything, because the source is pinned.
4. **Velero.** Both nightly schedules take every namespace but those of a list, and `relay-agent-sdn` and
   `relay-agent-vm` are not on it (`kubernetes/apps/backup/velero/helmrelease.yaml`). So the state Secrets go
   into the backup. Not read yet: a backup that holds one.

## Teardown

Reverse order, each step a merged pull request. The whole order, including the host tier and the
owner's part, is in `docs/runbooks/relay-agent-automation.md`. Every destroy plan is offered, approved
and cleared like an apply. The units have to be on for all of it: Flux changes and deletes nothing of a suspended
one, also not when the file of the unit goes.

1. `test_vm.enabled: false` in `site.yaml`, approved and applied. The hub reports no agent VM.
2. A commit points `path` of `kubernetes/apps/clusters/ai/relay-agent-iac-vm.yaml` at
   `./kubernetes/apps/relay-agent-iac/teardown/vm`. The overlay sets `destroy: true` on
   `relay-agent-pool` (stage 1).
3. A commit sets `template.protection: false`; approve and apply. Then a commit uncomments stage 2 of
   the overlay (`relay-agent-template`).
   **Open:** this destroy removes the VM and then ends red at the files on the image storage, Ubuntu's image and those of the relay
   releases, which the applier may not delete. Before this stage the module has to give them up without deleting them (a `removed` block
   with `destroy = false` for each of the two resources). That change is not made yet.
4. A commit points `path` of `kubernetes/apps/clusters/ai/relay-agent-iac-sdn.yaml` at
   `./kubernetes/apps/relay-agent-iac/teardown/sdn` (stage 3, `relay-agent-sdn`), once the destroys of steps 2 and 3 are
   **applied**. The notice and the guards are those of an apply. The module does not look for a guest that still names a
   VNet: a test (`scripts/tests/test_relay_agent_iac_manifests.py`) refuses this commit while stage 2 is commented out, and
   that both destroys were applied is for the reviewer to see.
5. The host tier and the owner's `relay-agent-owner-bootstrap.sh teardown`
   (`docs/runbooks/relay-agent-host-pull.md`, `docs/runbooks/relay-agent-bootstrap.md`).
6. When every workspace reports its destroy applied: a commit sets
   `RELAY_AGENT_IAC_PROVISION_MODE: "absent"` and
   `RELAY_AGENT_IAC_ABSENT_CONFIRM: "workspaces-destroyed"`. The Job removes the Kubernetes-auth
   roles, the eight policies and the documents, the state passphrases among them. The
   signing key of the releases stays unless the confirm value is `workspaces-destroyed-and-signing-key`.
   **The key of the agents' policy, `relay-fleet-policy`, stays with either value**, and nobody can log in for it any more.
   The operator removes it when the last policy that it signed has ended:
   `bao write transit/keys/relay-fleet-policy/config deletion_allowed=true`, then
   `bao delete transit/keys/relay-fleet-policy`.
7. Stage 4: one commit changes `kustomize.toolkit.fluxcd.io/prune` from `disabled` to `enabled` for the two workspace
   namespaces, which hold the state (`kubernetes/apps/relay-agent-iac/namespaces.yaml`), for the namespace that holds the
   signer's memory (`kubernetes/apps/relay-agent-release/namespace.yaml`; its ConfigMap goes with it), for the three
   Terraform objects (`sdn/terraform-sdn.yaml`, `vm/terraform-template.yaml` and `vm/terraform-pool.yaml` of
   `kubernetes/apps/relay-agent-iac/`), and for the rules
   that guard them (every object of `kubernetes/apps/relay-agent-guards/` and
   `kubernetes/apps/relay-agent-iac/approval-admission.yaml`). The rules `relay-agent-sdn-creates` and
   `relay-agent-vm-creates` get the word of their namespace from `scripts/relay_agent_site.py render`, in the same commit.
   What keeps the word stays in the cluster after its file is gone. The word in the cluster counts: the next step waits
   until every unit has applied this commit, and `relay-agent-iac-vm` applies it only while `relay-agent-iac-sdn` is
   Ready.
8. Remove `kubernetes/apps/clusters/ai/relay-agent-jobs.yaml`, then `relay-agent-iac-vm.yaml` and
   `relay-agent-iac-sdn.yaml` of the same directory: Flux deletes the three Terraform objects, and their controllers finish
   them, each with one more runner. When the three are gone, remove `relay-agent-iac.yaml` (Flux deletes the four namespaces and the
   state in them), then `relay-agent-release.yaml`, then `relay-agent-guards.yaml`, and `relay-agent-source.yaml` last of all.
   The controller of ADR 0052 is not this work's and stays, and the forge goes on signing.

Removing `openbao-provision-job.yaml` from Git does not undo its writes; step 6 does.

**A revert of the merge that brought the VM agent's login**, while R2 is not on, is one revert. The provision Job of before then writes
its own form of the bootstrap's policy again. **The operator reads that in its log**: the line `policies … written and verified` names
`relay-agent-iac-bootstrap`, and not `af-app-relay-vm-agent`. If it names both, the pod was still given the script of after the merge, and
the policy is the newer one. Then delete the Job, which Flux makes again within about ten minutes, and read the line once more:
`kubectl --context admin@ai -n openbao delete job openbao-relay-agent-iac-provision`.

The policy and the Kubernetes-auth role `af-app-relay-vm-agent` stay in OpenBao: that Job does not know them, also not in step 6. When the
merge comes again, there is nothing to do: the Job writes the policy, and of the role the ServiceAccount, the namespace, no selector of
namespaces, the audience, no address range, the policy, the three lifetimes of a token (an hour each) and the source of the alias. When it
does not come again, the operator removes them: `bao delete auth/kubernetes/role/af-app-relay-vm-agent`, then
`bao policy delete af-app-relay-vm-agent`. This page goes with the revert; the text of the pull request has the same.

**What this teardown leaves, on purpose or because nothing removes it:**

- the CRD `terraforms.infra.contrib.fluxcd.io`, which is ADR 0052's;
- on the hosts, the packages the bootstrap and the roles installed (`dnsmasq-base`, `git`, `ansible-core`
  and what they pulled in) stay: the teardown removes configuration, units, keys and state, and
  never a package another use of the host may depend on;
- the signing key of the releases, unless the confirm value names it, the key of the agents' policy (step 6), and the
  committed public key under `docs/keys/`.

## Human acts in this tier

They are rows of the one list, `docs/runbooks/relay-agent-automation.md`, "Human acts": decide the
inputs, unsuspend each unit, state that the passphrases are recoverable, merge the pull requests the
automation opens (the hosts' facts, the pin, each approval, each clearing), open and close the two logins of the bootstrap.

## Checks

```
python scripts/relay_agent_site.py check
python scripts/relay_agent_approval.py check
python -m unittest scripts.tests.test_relay_agent_iac_manifests scripts.tests.test_relay_agent_guards
bash scripts/tests/test-relay-agent-iac-provision.sh
```

All are offline. The unit tests also run the shell test where `bash` is available and the platform is
not Windows, so `script-tests.yaml` (which discovers `test_*.py`) covers it. `kubectl kustomize` is used
when installed, to compare the real kustomize with the test's own render; it contacts no cluster.

`scripts/tests/test_manifest_paths.py` lists the Flux paths the manifest lint builds, those of this
work among them.
