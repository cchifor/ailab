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
5. **State in a Kubernetes Secret, encrypted client-side** with a key from OpenBao, so neither etcd nor a backup holds
   a readable state.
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

1. **It has no authority outside its namespace.**
   - The chart's default RBAC lets the controller create, update and delete Secrets, ConfigMaps and Pods in every
     namespace. That amounts to cluster-admin. It is needed only because the controller watches every namespace by
     default.
   - Here `watchAllNamespaces: false`, `allowCrossNamespaceRefs: false` and `rbac.create: false`. Two hand-written
     Roles replace the chart's three ClusterRoles, and there is no ClusterRole or ClusterRoleBinding.
   - So there is **one controller instance per credential namespace**. A workspace with a different credential gets its
     own namespace, controller release, Roles and network policies. That costs one small pod each and means no
     instance can read another's token.
2. **Pull, and only merged `main`.** Each workspace reads a GitRepository of its own on the public mirror, without a
   credential, with `ref.branch: main` and `ref.commit` set. A commit that is not on `main` cannot be fetched. The
   branch planner is off.
3. **Approval by commit, against a pinned source.**
   - `approvePlan` is empty, or exactly `plan-main-<first 10 characters of the pin>`.
   - The source is pinned because the approval is a commit to the same repository. The controller discards a pending
     plan when its source revision moves, so with an unpinned source every approval would cancel the plan it approves
     (upstream issue #1878, open, confirmed in the v0.17.0 sources).
   - The controller also accepts `auto` and **any prefix** of the pending id. The test refuses both.
   - The review bots merge a clean, green pull request by themselves. So an approval pull request carries the
     `no-automerge` label and a person merges it. That is procedure (the runbook says it); nothing enforces it.
4. **Encrypted state and plan.** OpenTofu's own encryption (`TF_ENCRYPTION`: PBKDF2, AES-GCM, `enforced` for state and
   plan). A provision Job generates the passphrase once, in the cluster, and External Secrets delivers it. Without it no
   runner pod starts.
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

1. The proof has passed on the cluster, and its evidence is recorded in the runbook. The RBAC and network rules here
   were derived from the sources and have never run.
2. **The runner's OpenTofu is recent enough.** v0.17.0 bundles OpenTofu 1.12.1, while 1.12.15 is current. The releases
   between them fix security defects, among them GHSA-6v8p-grxf-g7q5 and GHSA-3mc8-9hxh-qf8w, through which a
   third-party module can read local files during `init`. The proof is not exposed: it calls no module and downloads
   nothing. A credentialed workspace waits for a runner with a fixed version, or records why it is not exposed.
3. It has its own namespace, controller instance, passphrase document and network rules (condition 1 of the Decision),
   and it adds only the egress its provider needs.
4. The provider archive has a reviewed path into the runner. The runner here has no internet access.

The Relay agent VM drafts were written against one shared controller that watches every namespace. They need: a
controller release per namespace (`crds: Skip` after this one), a GitRepository in each namespace, no `dependsOn`
across namespaces (the order moves to the Flux units), network policies with same-namespace peers, one artifact rule in
`flux-system` per instance, and images from the mirror.

## Upgrades

By hand. Renovate does not read HelmRelease values or OCIRepository objects in this repository. The controller and the
runner always move together. Read the release notes and the RBAC markers of the new tag, re-read the three digests from
`ghcr.io`, and re-run the proof. v0.17.0 removed the `v1alpha1` API, so breaking changes in a minor version do happen.

## Consequences

- One more controller pod, one CRD and, while it plans, one runner pod.
- Applying the zot entry restarts the registry, which is an outage (`docs/runbooks/registry-cache.md`).
- The state passphrase is a new GENERATED-ONCE document. Losing it loses the states it encrypted
  (`docs/runbooks/openbao-recovery.md`).
- Upstream signs its images with cosign. The signatures were **not** verified: the digests were read from the registry
  over TLS, and nothing else vouches for them.
