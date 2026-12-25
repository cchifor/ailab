# ADR 0052: an in-cluster, pull-based OpenTofu applier (tofu-controller), proven with a no-op plan first

**Status:** PROPOSED (2026-12-25). Merging this change accepts it.
**Relates to:** ADR 0001 (OpenTofu and Ansible, applied by hand), ADR 0014 and ADR 0050 (images through the zot
mirror, a unit shipped suspended), `docs/runbooks/tofu-controller.md`.

## Context

Every OpenTofu module here is applied by hand from a workstation. The Relay agent VM work needs one applied without a
person at a terminal, with a Proxmox token. That is a new class of component, so it gets its own decision, and it is
proven with a module that can touch nothing before any agent-pool code uses it.

The estate's rules for such an applier:

1. **Pull only.** It runs in the cluster and fetches. Nothing pushes to it.
2. **Merged `main` only.** It never plans a branch or a pull request.
3. **Manual approval, by commit.** A plan waits until a reviewed commit names it.
4. **No credential in forge CI.** Gitea Actions has no required approvals on environments, and any branch workflow can
   name any runner and read the repository's secrets.
5. **State in a Kubernetes Secret, encrypted client-side** with a key from OpenBao, so a backup, or any other copy of
   the state Secret alone, is not a readable state.
6. **The Talos control planes stay out.** A controller that runs on the cluster must not plan the machines the cluster
   runs on.

## Options

Read on the public web on 2026-12-25. There is **no official OpenTofu operator**: the OpenTofu project publishes none.
"The OpenTofu operator" is one of several community projects.

| | Maintained? | Approval by commit | Rules it breaks |
|---|---|---|---|
| **tofu-controller** (`flux-iac`, community; formerly Weave's tf-controller) | **Yes, thinly.** v0.17.0 of 2026-11-16, six releases since April, pushed this week. But about one active human maintainer: of 51 commits in six months, 17 are the dependency bot's, 15 one person's, the rest one or two each | Yes: `approvePlan` in the object, which Flux applies from git | None, with the scoping below |
| **OpenTofu Kubernetes Operator** (`twiechert/tofu-k8s-operator`) | One author, 1 star, last release v0.9.0 of 2026-03-14 | No: a `kubectl` annotation, or a GitHub pull request with a GitHub token | 3; its pull-request mode also 4 |
| **Burrito** (`padok-team`) | Yes: v0.16.0 of 2026-12-11. Calls itself pre-release, breaking changes in minor versions until 1.0 | No: auto-apply, or a button in its own UI | 3; plans go to its own datastore, encryption off by default |
| **Crossplane `provider-opentofu`** (`upbound`) | Yes: v1.2.1 of 2026-12-24 | No: a Workspace applies as soon as it changes | 3; also brings Crossplane |
| **Our own Job** on the official OpenTofu image | By us | Yes, and it could approve a hash of the plan itself | None, but it is code to write, review and keep |

Also looked at and dropped: infrakube (formerly terraform-operator: development pre-releases only, needs PostgreSQL),
terranetes-controller, the Argo CD Terraform controller (needs Argo CD), Terrakube (a platform of its own), Atlantis
(webhooks and forge credentials), HashiCorp's operator (a SaaS account).

## Decision

**Install tofu-controller v0.17.0.** It is the only existing one that waits for an approval that lives in git, and it
fetches through the Flux sources the cluster already trusts. If it stops being maintained, the fallback is our own
Job, not another operator: the modules, the encrypted states and the approval commits carry over.

`scripts/tests/test_tofu_controller.py` pins each condition.

1. **It has no authority outside its two namespaces.**
   - The chart's default RBAC lets the controller create, update and delete Secrets, ConfigMaps and Pods in every
     namespace. That amounts to cluster-admin. It is needed only because the controller watches every namespace by
     default.
   - Here `watchAllNamespaces: false`, `allowCrossNamespaceRefs: false` and `rbac.create: false`. Three hand-written
     Roles replace the chart's three ClusterRoles, and there is no ClusterRole or ClusterRoleBinding.
   - **The controller and the module code live in different namespaces**, `tofu-controller` and
     `tofu-controller-proof`. The controller may approve a plan (it may patch the Terraform object); the runner, which
     runs module code, must not. In one namespace a Role cannot keep them apart: `create` on Secrets cannot be tied to a
     name, and whoever has it can have Kubernetes write a token for any ServiceAccount of that namespace into a Secret.
     The chart has no value for the watched namespace, so the HelmRelease patches `RUNTIME_NAMESPACE`.
   - **The runner writes one workspace, by name:** `update` on its state Secret, `delete` on its plan, `get` and
     `update` on its lock. Its `create` is tied to the same names by a ValidatingAdmissionPolicy, which also refuses
     ServiceAccount token Secrets in that namespace to everybody.
   - **Its reading is the residual.** It may read every Secret and ConfigMap of the workspace namespace: it finds its
     plan, and OpenTofu its workspaces, with a LIST by label, and `resourceNames` cannot narrow that. So this namespace
     holds nothing but what the runner is handed anyway: state, plan, passphrase and mTLS material (the CA in it is
     this controller instance's own and signs nothing else).
   - So there is **one controller instance and one pair of namespaces per credential**. That costs one small pod each
     and means no instance can read another's token.
2. **Pull, and only merged `main`.** Each workspace reads a GitRepository of its own on the public mirror, without a
   credential, with `ref.branch: main` and `ref.commit` set. A commit that is not on `main` cannot be fetched. The
   branch planner is off.
3. **Approval by commit, against a pinned source.**
   - `approvePlan` is empty, or exactly `plan-main-<first 10 characters of the pin>`.
   - The source is pinned because the approval is a commit to the same repository. The controller discards a pending
     plan when its source revision moves, so with an unpinned source every approval would cancel the plan it approves
     (upstream issue #1878, open, confirmed in the v0.17.0 sources).
   - The controller also accepts `auto` and **any prefix** of the pending id. The test refuses both.
   - **What CI checks is what runs.** The runner executes the module as it was at the pin, not as it is on `main`. So once
     a pin is set, the test reads that commit from the repository's history and holds it to the same rule as the working
     tree. While an approval is open the two must be identical.
   - The review bots merge a clean, green pull request by themselves. So an approval pull request carries the
     `no-automerge` label and a person merges it. That is procedure (the runbook says it); nothing enforces it.
4. **Encrypted state and plan.** OpenTofu's own encryption (`TF_ENCRYPTION`: PBKDF2, AES-GCM, `enforced` for state and
   plan). A provision Job generates the passphrase once, in the cluster, and External Secrets delivers it. Without it no
   runner pod starts.
   - **What it protects:** a copy of the state Secret without the passphrase. Velero is such a copy: the rendered
     passphrase Secret carries the exclusion label.
   - **What it does not protect:** the state in the cluster. The passphrase Secret is in the same namespace and the same
     etcd, so whoever can read both reads the state: the controller, the runner, a cluster administrator. An etcd
     snapshot holds both too; there it is the API server's encryption at rest that protects them (secretbox,
     `docs/runbooks/openbao-recovery.md`), not this.
   - **The Job generates only until the first apply.** The commit that approves it sets `MAY_GENERATE=no`. The test
     refuses an approval without it, and refuses `yes` for good once the history has a `no`. After that a missing
     document means a wiped vault, and a new passphrase would overwrite the last copy of the old one, which is the
     rendered Secret.
5. **Images and chart by digest, through zot.** The sync allowlist gains three `ghcr.io` repositories, each by exact
   name. The cluster fetches nothing of the applier from the internet.
6. **Default-deny network.** The controller reaches the API server, the source-controller, its runners and DNS. The
   runner reaches the API server and DNS: no internet, no Proxmox, no OpenBao.
7. **The control planes stay out.** The repository holds one Terraform object, and the test lists it by path. A
   second one is a review decision. `kubernetes/infra` itself is never a workspace.

## The proof

`kubernetes/infra/tofu-controller-proof` has no provider and no resource, only one constant output. The output is what
makes the approval testable: a module with nothing at all plans as "No changes" and never asks. The first plan is
"Changes to Outputs", "without changing any real infrastructure", and waits. After the approval commit it writes the
encrypted state. Every later plan is "No changes".

Merging this change starts nothing: both Flux units ship suspended. The runbook has the sequence.

## What approval does not cover

- **Module code already runs while planning**, as the same ServiceAccount, in the same pod and with the same secrets as
  when applying: tofu-controller has one identity per workspace. The approval holds back what the plan would change. It
  does not hold back a provider or a data source that acts while it plans, and the plan a reviewer reads is written by
  that same runner. What stands against that is the pin: only module code merged to `main`, at one commit, ever runs. For
  a workspace with a credential, that credential is in reach at plan time, so its rights must be ones the module may have
  without an approval.
- **The approval names a commit, not the plan's content.** Every plan of one pin has the same id, and the controller
  plans once more just before it applies. If the real infrastructure changed after the review, what is applied can
  differ from what was read. For the proof module it cannot. A workspace with real resources must accept this or
  close it, and the approval must be removed once applied, or it also approves the next plan of that commit.
- **It is a gate against unreviewed change, not against a cluster administrator.** Anyone who may patch the Terraform
  object can approve with `kubectl`, and Flux only reverts that afterwards.
- **The readable plan is plain text** in a ConfigMap. OpenTofu hides values marked sensitive in the `human` form. The
  `json` form does not, so it is not to be used.

## Before the first workspace that holds a credential

This change installs none. Each of these is a condition for one:

1. The proof has passed on the cluster, and its evidence is recorded in the runbook. The Roles and the admission rule
   ran with the real images against a local API server (runbook, "What has been run"). The network rules have not.
2. **The runner's OpenTofu is recent enough.** v0.17.0 bundles OpenTofu 1.12.1, while 1.12.15 is current. The releases
   between them fix security defects, among them GHSA-6v8p-grxf-g7q5 and GHSA-3mc8-9hxh-qf8w, through which a
   third-party module can read local files during `init`. The proof is not exposed: it calls no module and downloads
   nothing. A credentialed workspace waits for a runner with a fixed version, or records why it is not exposed.
3. It has its own pair of namespaces, controller instance, passphrase document, admission rule and network rules
   (condition 1 of the Decision), and it adds only the egress its provider needs.
4. The provider archive has a reviewed path into the runner. The runner here has no internet access.
5. **Its passphrase can be recovered before its first apply.** Unlike a generated password, an encryption key cannot be
   set anew. `MAY_GENERATE` is `no`; a nightly raft snapshot taken after the passphrase was generated is verified
   off-site (`docs/runbooks/openbao-recovery.md`, "Raft snapshot"); and the owner has test-opened the escrow which that
   snapshot is encrypted to (`docs/runbooks/owner-escrow.md`).

The Relay agent VM drafts were written against one shared controller that watches every namespace. They need: a
controller release and a workspace namespace per credential (`crds: Skip` after this one), a GitRepository in each
workspace namespace, no `dependsOn` across namespaces (the order moves to the Flux units), the runner's names in both the
Role and the admission rule, one artifact rule in `flux-system` per instance, and images from the mirror.

## Upgrades

By hand. Renovate does not read HelmRelease values or OCIRepository objects in this repository. The controller and the
runner always move together. Read the release notes and the RBAC markers of the new tag, re-read the three digests from
`ghcr.io`, check that the chart still renders `RUNTIME_NAMESPACE` where the HelmRelease patches it, and re-run the proof.
v0.17.0 removed the `v1alpha1` API, so breaking changes in a minor version do happen.

## Consequences

- One more controller pod, one CRD and, while it plans, one runner pod.
- Applying the zot entry restarts the registry, which is an outage (`docs/runbooks/registry-cache.md`).
- The state passphrase is a new GENERATED-ONCE document. Losing it loses the states it encrypted
  (`docs/runbooks/openbao-recovery.md`). For the proof that is one constant output.
- The script tests now check out the full history: the module at the pin and a closed `MAY_GENERATE` are read from it.
- Upstream signs its images with cosign. The signatures were **not** verified: the digests were read from the registry
  over TLS, and nothing else vouches for them.
