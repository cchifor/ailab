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

- **Inside the two units** the files are a closed set, because the tests read files and Flux applies what it builds from
  them. Every file, object and field that Flux applies is listed there. A kustomize or Flux patch, values from elsewhere, an
  annotation that keeps an object out of the cluster, a new kind or a second document fails. `manifests.yaml` also builds
  both units and compares them with what the tests read.
- **Outside them** the test parses every YAML and JSON file of the repository, whatever its name or directory. None may name
  the applier, give a right to a group that its accounts are in, or open the network for its pods.
- **The second applier is the Relay agent's** (`docs/runbooks/relay-agent-applier.md`), reviewed in a change of its own, with
  controllers, namespaces and workspaces of its own. Its files are listed in the test (`SECOND`). They may name the software
  and the kind of its objects, and none may name this applier's namespaces, accounts, workspace, units or directories.
- **Only the parent unit applies `clusters/ai`.** A second Flux unit over that directory could patch both units after every
  check of their files, for example unsuspend them. So no other unit and no kustomization may reach that directory or the
  two units by a path that is written in a file here, and nothing else may define the parent unit or its source, or a
  second source of this repository, however its address is written. The parent itself is pinned: its path, its source and
  the branch `main`.
- **Every Flux unit is a file of `clusters/ai`,** where `test_manifest_paths.py` lists the reviewed sources. A unit
  elsewhere could apply another repository past that list. And no kustomization changes the kind, the API version or the
  name of an object by a patch, or aims a patch or a replacement at a Flux object: either could turn a harmless object into
  a unit after every check of the files.
- **The tests are a tripwire, not the control.** They run from the pull request's own copy, and they see only what the
  files here say ("What the tests cannot see", below). **The controls before any unsuspend are conditions 6 and 7 below:**
  the reviewers' policy, which makes the owner approve these paths, and the admission rule on Terraform objects.

1. **It has no authority outside its two namespaces.**
   - The chart's default RBAC lets the controller create, update and delete Secrets, ConfigMaps and Pods in every
     namespace. That amounts to cluster-admin. It is needed only because the controller watches every namespace by
     default.
   - Here `watchAllNamespaces: false`, `allowCrossNamespaceRefs: false` and `rbac.create: false`. Three hand-written
     Roles replace the chart's three ClusterRoles, and there is no ClusterRole or ClusterRoleBinding.
   - **The controller and the module code live in different namespaces**, `tofu-controller` and
     `tofu-controller-proof`. The controller's Role lets it patch the Terraform object, for its finalizer; the runner, which
     runs module code, must not. (The rule of condition 7 below refuses the controller a change of the spec, so it cannot
     approve a plan either. The two namespaces stay as the second line.)
     In one namespace a Role cannot keep them apart: `create` on Secrets cannot be tied to a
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
     `no-automerge` label and a person merges it. That is procedure (the runbook says it), and it fails open: without the
     label, a bot may merge an approval, an unsuspend or a change of the pin. The proof waits for the rule that closes
     this (condition 6 below).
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
7. **The control planes stay out.** These two units hold one Terraform object, and the test lists it by path. Any
   other is a review decision: the Relay agent's three are listed by `scripts/tests/test_relay_agent_iac_manifests.py`. `kubernetes/infra` itself is never a workspace.

## The proof

`kubernetes/infra/tofu-controller-proof` has no provider and no resource, only one constant output. The output is what
makes the approval testable: a module with nothing at all plans as "No changes" and never asks. The first plan is
"Changes to Outputs", "without changing any real infrastructure", and waits. After the approval commit it writes the
encrypted state. Every later plan is "No changes".

Merging the change that brought this record started nothing: both Flux units shipped suspended. They are on since 2026-12-28. The
runbook has the sequence, and what the cluster showed.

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
- **It is a gate against unreviewed change, not against a cluster administrator.** Without condition 7 below, anyone who may
  patch the Terraform object can approve with `kubectl`, and Flux only reverts that afterwards. (When this was written, one
  such identity belonged to an agent, ADR 0025.)
- **The readable plan is plain text** in a ConfigMap. OpenTofu hides values marked sensitive in the `human` form. The
  `json` form does not, so it is not to be used; and a test holds that a workspace's credential goes to its provider's
  own block and nowhere else (`ThePlanHoldsNoValue` in `scripts/tests/test_relay_agent_tofu_modules.py`).

## What the tests cannot see

These ways past `test_tofu_controller.py` are known and accepted, because it is not the control. A right that the runner's
account gets in one of these ways serves module code only, and that is what `main` had at the pin.

- **The tests themselves.** A pull request can change them together with what they hold. Condition 6 covers the file.
- **What comes from elsewhere.** Flux also applies directories of other repositories (`platform`, `trueswarm-admin` and more),
  and charts from registries. Any of them can hold an object that names this applier. **Conditions 6 and 7 do not stop that
  either:** most of these units run as the same Flux account that condition 7 lets through. It would refuse `auto` from
  there, but not the exact id of a plan. What stands against it is the review in those repositories.
- **A name that is put together later.** Helm templates and chart values, values kept in an encrypted Secret, Flux's
  `postBuild`, a kustomize `namePrefix` or `replacements`, a script that a Job runs.
- **An object that reaches the applier without naming it.** The test knows two: a binding to `system:serviceaccounts` or
  `system:authenticated`, and a cluster-wide Cilium policy that is not bound to other namespaces. It does not know a selector
  on namespaces, a wildcard in a name, or a webhook or Kyverno policy that matches more than it names. One example is a
  Kyverno ClusterPolicy that mutates every Flux Kustomization in `flux-system`, and so unsuspends these two. Another is a
  Job in `flux-system` that runs with the account of kustomize-controller and sets `suspend: false` on every Kustomization
  it finds: it names no unit. (Such a Job is refused from the day the Flux unit `relay-agent-guards` runs, by its rule
  `relay-agent-guard-accounts`, and before that by `scripts/tests/test_relay_agent_guards.py`.)
- **A digest that was swapped.** The test sees that the chart and the images are pinned by digest, not that the digest is the
  reviewed one. Condition 9 covers that.
- **What an account can do already.** Whoever holds `cluster-admin` needs no file at all (condition 7).
- **Files that are no YAML.** Outside `kubernetes/` they are not read. Inside, and in three Helm templates of the `helmtest`
  smoke chart, the names are searched as text, line by line. No kustomization may build from any of these.
- **A checkout that differs from the commit.** The tests read the checked-out files. A git attribute that converts a file on
  checkout would show them something else than Flux gets.

## Before the first workspace that holds a credential

This change installs none. Each of these is a condition for one. Conditions 6, 7 and 10 are also preconditions of the proof
(runbook, steps 3 and 5):

1. The proof has passed on the cluster, and its evidence is recorded in the runbook. The Roles and the admission rule
   ran with the real images against a local API server (runbook, "What has been run"). The network rules have not.
2. **The runner's OpenTofu is recent enough.** v0.17.0 bundles OpenTofu 1.12.1; 1.12.15 was current when this was
   written. The releases between them fix security defects, among them GHSA-6v8p-grxf-g7q5 and GHSA-3mc8-9hxh-qf8w,
   through which a third-party module can read local files during `init`. The proof is not exposed: it calls no module
   and downloads nothing. A credentialed workspace waits for a runner with a fixed version, or records why it is not
   exposed.
3. It has its own pair of namespaces, controller instance, passphrase document, admission rule and network rules
   (condition 1 of the Decision), and it adds only the egress its provider needs.
4. The provider archive has a reviewed path into the runner. The runner here has no internet access.
5. **Its passphrase can be recovered before its first apply.** Unlike a generated password, an encryption key cannot be
   set anew. `MAY_GENERATE` is `no`; a nightly raft snapshot taken after the passphrase was generated is verified
   off-site (`docs/runbooks/openbao-recovery.md`, "Raft snapshot"); and the owner has test-opened the escrow which that
   snapshot is encrypted to (`docs/runbooks/owner-escrow.md`).
6. **An approval, an unsuspend and a change of the pin need the owner.** Without it a bot can merge any of them, and the
   `no-automerge` label fails open. No file here shows whether it is met: the list is in another repository, so it is read
   there before the merges of steps 3 and 5 (runbook).
   - **Where the rule lives:** the reviewers run in packaged mode (reviewer 0.3.5). They take the paths that need the owner
     from `owner_approval_paths_by_repo` in `policy.json`, on `main` of `chifor/reviewer-coord`, and read that file again
     before every merge. The role variable `pr_reviewer_owner_approval_paths_by_repo`, which has the paths since #2711, only
     feeds the `config.json` of the legacy reviewer. Neither that merge nor a converge of the reviewer VMs changes anything
     here.
   - **What meets it is an act of the owner:** these six entries join the ones that `policy.json` has for `cchifor/ailab`, the
     `epoch` stays the same, and both readers report the new digest (`docs/runbooks/dev-workers.md`, "Protected files and
     the reviewer policy"):

     ```json
     "kubernetes/apps/tofu-controller/", "kubernetes/apps/tofu-controller-proof/",
     "kubernetes/apps/clusters/ai/tofu-controller.yaml", "kubernetes/apps/clusters/ai/tofu-controller-proof.yaml",
     "kubernetes/infra/tofu-controller-proof/", "scripts/tests/test_tofu_controller.py"
     ```

   - **Who approves:** the owner, for one act at a time and after seeing its difference. The operator may do it instead where the row
     of the act says "delegable to the operator by the owner's recorded word" (that word is of 2026-12-26;
     `docs/runbooks/relay-agent-automation.md`, "Human acts"). They then write "approved by the operator, delegated by the owner" and
     the time as a comment into the pull request, never as the owner's approval. The operator merges with
     `scripts/gitea-owner-merge.sh`. A delegated act is weaker than two people behind one act: no check can tell such a merge from one
     without an approval. What remains is the comment, and that both reviewers approved exactly that commit.
   - **What the list for the Relay agent's applier has beyond that** (decided on 2026-12-26): the whole directory
     `kubernetes/apps/clusters/ai/`, `flux-system/` with it, because a change there can alter what Flux applies here. The price:
     from the owner's act on, every new or changed unit of any application needs the owner too. Since November that was about one
     merge in forty.
   - Left out on purpose: the shared CI workflows, which would put the owner into everybody's pull requests. The exceptions are
     the three whose checks the merge rule of `main` waits for: `manifests.yaml`, `rules-lint.yaml` and `script-tests.yaml`.
7. **Only Flux may write what decides an apply. Met for the proof's Terraform object** by
   `kubernetes/apps/tofu-controller/approval.yaml`, in the controller unit, which is Ready before the proof unit starts. A
   ValidatingAdmissionPolicy on `terraforms` in the workspace namespace: only
   `system:serviceaccount:flux-system:kustomize-controller` may create one or change its `spec`. The whole of it, not a list of
   fields: `force` applies a waiting plan without an approval, and `destroy` turns an approved plan into another one. The one
   exception is the stop by hand: anybody may set `suspend: true`. Nobody but Flux starts the object again, and Flux does so at its
   next pass, so the stop that lasts is a commit (runbook, "Stop it"). For everybody, Flux too,
   `approvePlan` must match `^(|plan-main-[0-9a-f]{10})$`, no object is made with an approval in it, and `force`, a destroy
   when the object is deleted, an interactive runner and a source in another namespace are refused.
   The rule covers the Terraform object alone. The source beside it falls under condition 8, which the proof does not meet. And it
   does not ask what else changes while an approval stands: that is a rule for the reviewer (runbook, step 5).
   **Before the first approval in a workspace with a real resource,** its rule must also refuse the two marks that tell Flux to
   leave an object as it is, `kustomize.toolkit.fluxcd.io/reconcile: disabled` and `kustomize.toolkit.fluxcd.io/ssa: Ignore`, so
   that no mark on it holds a clearing back. The rule of the Relay agent's three workspaces refuses them
   (`kubernetes/apps/relay-agent-iac/approval-admission.yaml`). The proof has no real resource: its runbook reads on the object
   that the commit has arrived (steps 6 and 7).
   `scripts/relay_agent_guards_measure.py` asks a real API server, and step 4 of the runbook asks the cluster. The first reason
   was an agent identity with `cluster-admin`, which is gone (ADR 0025). The rule stays needed: without it one `kubectl patch`
   approves a plan.
   The rule does not bind an administrator. Whoever holds `cluster-admin` can still delete the policy or act as
   Flux, but no longer by one patch of one field.
   **Before any credential lies in a namespace of the applier or of a workspace,** admission guards after the pattern of
   ADR 0051 must also hold which workloads, ServiceAccounts and images may run there, and refuse foreign RoleBindings,
   ExternalSecrets, NetworkPolicies and `exec`: a manifest anywhere in Flux can start a pod there and read the Secret
   without touching a path that needs the owner.
   **The Relay agent's applier has both** in its own namespaces (`kubernetes/apps/relay-agent-guards`,
   `docs/runbooks/relay-agent-applier.md`, "The guards"): a namespace that holds a Proxmox token has admission guards
   after ADR 0051's pattern, which also hold who writes a Terraform object and its `approvePlan`, applied by a unit of
   their own before the first credential exists there. The namespace of this proof has the rule on its Terraform object and
   not the guards, so no credential may lie there.
8. **The source is verified. NOT met yet.** The pin and the approval come through `main` of the public mirror, which nothing
   authenticates: whoever can write there can approve, past the forge and its tests. Two sources
   have to be covered: the workspace's own, which carries the module, and `flux-system`, through which the pin and the
   approval arrive. For the first: `spec.verify` on its GitRepository, or a read-only source from Gitea. For the second,
   one of two, and **the owner chooses when the first credential comes**: `flux-system` itself verifies commit signatures
   (merges signed by Gitea; a change for the whole cluster), or the Terraform object and its pin move into a unit of
   their own whose source is verified.
   **The Relay agent's applier has the second**: Gitea signs approved merges, and all its units read
   a GitRepository of their own that verifies `HEAD` with that one key (`docs/runbooks/relay-agent-applier.md`, "Condition 8:
   the two sources"). For its workspaces the condition is met when row 8 there names
   a commit that the cluster has verified, and the pinned key; a test refuses the first credentialed workspace before that,
   and refuses the row without both. The owner's choice is the merge of `relay-agent/forge-key`. The workspace of this proof
   holds no credential, reads no verified source, and stays under "NOT met".
   **One account.** Most Flux units of the estate run as the account that the rule of condition 7 lets through ("What the tests
   cannot see"). So that rule says that Flux wrote a change, and not which unit brought it.
9. **The upstream artifacts are verified** (runbook, step 2).
   - **The two images:** cosign verifies the pinned digests against the identity that releases them. Read, not verified,
     on 2026-12-26: ghcr.io has a signature for both, whose certificate names
     `https://github.com/flux-iac/tofu-controller/.github/workflows/release.yaml@refs/tags/v0.17.0`, issued by
     `https://token.actions.githubusercontent.com`.
   - **The chart has no upstream signature**, and upstream's chart workflow does not sign. So its digest is recorded, and
     its unpacked files are compared, file by file, with the chart directory in the sources of that tag. Not by building
     the package again: what `helm package` writes is not the same bytes twice.
10. **The provision script has run against a real OpenBao.** It holds the breakglass root token and generates a passphrase that
    nothing can replace. **Met** by part A of `scripts/tests/test-openbao-relay-agent-iac-provision.sh`, a step of
    `manifests.yaml`: under the Job's image and as its user, against a `bao server -dev-tls`, with generation open and closed.
11. **DNS is not a way out.** A Cilium DNS rule limits the runner's lookups to `*.cluster.local` and the endpoint of its
    provider. Today the runner may ask CoreDNS for any name, so module code could send what it read to the internet as
    a series of lookups.

The Relay agent VM drafts were written against one shared controller that watches every namespace. They need: a
controller release and a workspace namespace per credential (`crds: Skip` after this one), a GitRepository in each
workspace namespace, no `dependsOn` across namespaces (the order moves to the Flux units), the runner's names in both the
Role and the admission rule, one artifact rule in `flux-system` per instance, and images from the mirror.

## Upgrades

By hand. Renovate does not read HelmRelease values or OCIRepository objects in this repository. The controller and the
runner always move together. Read the release notes and the RBAC markers of the new tag, re-read the three digests from
`ghcr.io`, check that the chart still renders `RUNTIME_NAMESPACE` where the HelmRelease patches it, and re-run the proof.
Read in the new sources how the controller writes its finalizer: v0.17.0 sends a merge patch of the difference, and a version
that writes the whole object, or anything in its `spec`, is refused by the rule of condition 7.
v0.17.0 removed the `v1alpha1` API, so breaking changes in a minor version do happen.

## Consequences

- One more controller pod, one CRD and, while it plans, one runner pod.
- Applying the zot entry restarts the registry, which is an outage (`docs/runbooks/registry-cache.md`).
- The state passphrase is a new GENERATED-ONCE document. Losing it loses the states it encrypted
  (`docs/runbooks/openbao-recovery.md`). For the proof that is one constant output.
- The script tests now check out the full history: the module at the pin and a closed `MAY_GENERATE` are read from it.
- Upstream signs its images with cosign, and not the chart. The signatures were **not** verified: the digests were read
  from the registry over TLS, and nothing else vouches for them (condition 9 above).
